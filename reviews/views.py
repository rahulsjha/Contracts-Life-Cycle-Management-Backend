from __future__ import annotations

import hashlib
import io
import os
import uuid
import mimetypes

from urllib.parse import urlencode

from django.core.cache import cache
from django.db.models.fields.json import KeyTransform
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.http import HttpResponse, FileResponse
from django.utils import timezone
from django.conf import settings
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from authentication.r2_service import R2StorageService

from .models import ReviewContract, ReviewComment
from .serializers import (
    ReviewContractCreateSerializer,
    ReviewContractDetailSerializer,
    ReviewContractListSerializer,
    ReviewAcceptanceSerializer,
    ReviewRejectionSerializer,
    ReviewCommentSerializer,
    ReviewCommentCreateSerializer,
    ReviewCommentUpdateSerializer,
    resolve_author_display_name,
)
from .services import (
    attach_clause_matches,
    compute_risk_score,
    extract_text_with_ocr_fallback,
    generate_voyage_embedding,
    gemini_extract_and_review,
    normalize_analysis_shape,
    naive_fallback_extract,
    detect_contract_type,
)


MAX_UPLOAD_BYTES = 25 * 1024 * 1024
ALLOWED_EXTENSIONS = {"pdf", "docx", "txt"}

# The comment endpoints accept JSON (the review upload endpoints are multipart only),
# so each comment @action opts JSONParser back in.
COMMENT_PARSERS = [JSONParser, FormParser, MultiPartParser]
# UUID4 as rendered by DRF/DefaultRouter; keeps non-UUID ids from reaching the ORM.
UUID_RE = r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'

# ----------------------------------------------------------------------------
# Review list caching
#
# The list page is read on every visit to the Review screen and changes only
# when someone in the tenant uploads, re-analyses, decides on or deletes a
# review. It is cached per tenant behind a version token: invalidating means
# dropping the token, after which the next reader mints a new one and every key
# built from the old token is unreachable (and expires on its own). That avoids
# having to enumerate the page/query-string permutations a tenant may have
# cached.
#
#   reviews:list:ver:{tenant}                      -> version token
#   reviews:list:{tenant}:{version}:{fingerprint}  -> a rendered list response
#
# The fingerprint covers the host, path and the full query string (`q`, `page`,
# ...), so two different queries never share an entry.
#
# The TTL is deliberately short. It is the safety net for the one mutation that
# changes a listed field without passing through this viewset: deleting a
# `contracts.Contract` bulk-nulls `review_contracts.contract_id` via
# `on_delete=SET_NULL`, which is a queryset UPDATE and therefore fires no signal
# anyone can hook. `contract_id` is in the list payload, so that edit would
# otherwise stay hidden until the next write.
REVIEW_LIST_CACHE_TTL = int(os.getenv('REVIEW_LIST_CACHE_TTL', '60'))
REVIEW_LIST_VERSION_TTL = int(os.getenv('REVIEW_LIST_VERSION_TTL', '86400'))


def _list_version_key(tenant_id) -> str:
    return f'reviews:list:ver:{tenant_id}'


def invalidate_review_list_cache(tenant_id) -> None:
    """Drop the tenant's cached review list. Never raises."""
    if not tenant_id:
        return
    try:
        cache.delete(_list_version_key(tenant_id))
    except Exception:
        pass


class ReviewContractViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    # Exactly the columns `ReviewContractListSerializer` renders.
    #
    # The four it does not read - `extracted_text`, `analysis`, `embedding` and
    # `review_text` - are the bulk of the row. On one real tenant, 10 rows weigh
    # 89 kB on the wire (61 kB of it `extracted_text`) to produce a 4.5 kB
    # response; a full page of 50 would be several megabytes pulled across the
    # pooler and thrown away.
    #
    # Deferring is applied to `list` alone. Every other action wants the whole
    # record - `_is_owner` reads `created_by`, the comment actions read
    # `tenant_id`, the detail serializer reads `analysis` and `review_text` -
    # and on a deferred instance each of those would cost its own extra query.
    LIST_FIELDS = (
        'id',
        'title',
        'original_filename',
        'contract_id',
        'contract_type',
        'file_type',
        'size_bytes',
        'status',
        'review_status',
        'created_at',
        'updated_at',
        'reviewed_at',
    )

    def get_queryset(self):
        # Reviews are visible to the whole tenant: a review is a shared work item
        # and its comment thread needs more than one participant. Tenancy is the
        # only scope here, and it is still mandatory - a request whose JWT carries
        # no tenant claim sees nothing at all (empty queryset, not "everything").
        #
        # Widening reads does NOT widen writes. Actions that mutate or destroy
        # someone else's upload keep an explicit uploader check below; see
        # `_require_owner`.
        tenant_id = getattr(self.request.user, 'tenant_id', None)
        qs = ReviewContract.objects.none()
        if tenant_id:
            qs = ReviewContract.objects.filter(tenant_id=tenant_id)

        q = (self.request.query_params.get('q') or '').strip()
        if q:
            from django.db.models import Q
            qs = qs.filter(Q(title__icontains=q) | Q(original_filename__icontains=q))

        if self.action == 'list':
            # `analysis_summary` is a handful of scalars buried in a JSON blob
            # that can run to several kB. Pulling the summary out in the database
            # keeps the rest of the blob there; the serializer uses the
            # annotation when it is present and falls back to `obj.analysis`
            # (the full record) for every other action.
            qs = qs.only(*self.LIST_FIELDS).annotate(
                _analysis_summary=KeyTransform('analysis_summary', 'analysis')
            )
        return qs

    # ------------------------------------------------------------------
    # List caching (see the key/invalidation notes at the top of this module)
    # ------------------------------------------------------------------

    @staticmethod
    def _list_version(tenant_id):
        """The tenant's current list-cache token, or None if caching is unusable."""
        key = _list_version_key(tenant_id)
        try:
            version = cache.get(key)
            if version is None:
                version = uuid.uuid4().hex
                # `add` rather than `set`: two readers racing on a cold cache
                # settle on one token instead of each minting their own.
                if not cache.add(key, version, REVIEW_LIST_VERSION_TTL):
                    version = cache.get(key) or version
            return str(version)
        except Exception:
            return None

    def _list_cache_key(self, request, tenant_id):
        version = self._list_version(tenant_id)
        if version is None:
            return None
        fingerprint = hashlib.sha256(
            '|'.join(
                (
                    request.get_host(),
                    request.path,
                    urlencode(sorted(request.query_params.lists()), doseq=True),
                )
            ).encode('utf-8')
        ).hexdigest()[:32]
        return f'reviews:list:{tenant_id}:{version}:{fingerprint}'

    def list(self, request, *args, **kwargs):
        # A tenant claim is what scopes this endpoint, and without one the
        # queryset is empty by design. Nothing is cached in that case, so a
        # tenantless request can never read from - or write to - a tenant's
        # entry. Every key is scoped by tenant id.
        tenant_id = getattr(request.user, 'tenant_id', None)
        cache_key = self._list_cache_key(request, tenant_id) if tenant_id else None

        if cache_key:
            try:
                cached = cache.get(cache_key)
            except Exception:
                cached = None
            if cached is not None:
                return Response(cached)

        response = super().list(request, *args, **kwargs)

        if cache_key and response.status_code == 200:
            try:
                cache.set(cache_key, response.data, REVIEW_LIST_CACHE_TTL)
            except Exception:
                pass
        return response

    def _is_owner(self, rc: ReviewContract) -> bool:
        """True when the caller uploaded this review.

        `user_id` arrives as a str from the JWT claims while `created_by` is a
        UUID, so both sides are stringified before comparison.
        """
        user_id = getattr(self.request.user, 'user_id', None)
        return bool(user_id) and str(rc.created_by) == str(user_id)

    def _require_owner(self, rc: ReviewContract, verb: str):
        """Return a 403 Response when the caller is not the uploader, else None."""
        if self._is_owner(rc):
            return None
        return Response(
            {'success': False, 'error': f'Only the uploader can {verb} this review.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return ReviewContractDetailSerializer
        elif self.action == 'list':
            return ReviewContractListSerializer
        return ReviewContractListSerializer

    def create(self, request, *args, **kwargs):
        user = request.user
        tenant_id = getattr(user, 'tenant_id', None)
        user_id = getattr(user, 'user_id', None)
        if not tenant_id or not user_id:
            return Response({'success': False, 'error': 'Missing tenant/user id'}, status=status.HTTP_400_BAD_REQUEST)

        file_obj = request.FILES.get('file')
        if not file_obj:
            return Response({'success': False, 'error': 'No file provided. Use form field name "file".'}, status=status.HTTP_400_BAD_REQUEST)

        if getattr(file_obj, 'size', 0) > MAX_UPLOAD_BYTES:
            return Response({'success': False, 'error': 'File too large. Max size is 25MB.'}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

        filename = getattr(file_obj, 'name', '') or 'upload'
        ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
        if ext not in ALLOWED_EXTENSIONS:
            return Response({'success': False, 'error': 'Only .pdf, .docx and .txt files are supported.'}, status=status.HTTP_400_BAD_REQUEST)

        meta_ser = ReviewContractCreateSerializer(data=request.data)
        meta_ser.is_valid(raise_exception=True)
        title = (meta_ser.validated_data.get('title') or '').strip()
        analyze = bool(meta_ser.validated_data.get('analyze', True))

        # Optional link to the contract this review belongs to. Resolved before
        # the file is uploaded to R2 so a bad reference cannot leave an orphan
        # object behind. A contract outside the caller's tenant is rejected, not
        # silently ignored.
        linked_contract = None
        contract_ref = meta_ser.validated_contract_ref()
        if contract_ref:
            from contracts.models import Contract

            linked_contract = Contract.objects.filter(id=contract_ref, tenant_id=tenant_id).first()
            if linked_contract is None:
                return Response(
                    {'success': False, 'error': 'Contract not found in this tenant.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Read bytes once (upload + extraction)
        file_bytes = file_obj.read()

        r2 = R2StorageService()
        # Store under dedicated prefix
        bio = io.BytesIO(file_bytes)
        bio.name = filename
        info = r2.upload_review_contract_file(
            file_obj=bio,
            tenant_id=str(tenant_id),
            user_id=str(user_id),
            filename=filename,
        )

        rc = ReviewContract.objects.create(
            tenant_id=tenant_id,
            created_by=user_id,
            contract=linked_contract,
            title=title or os.path.splitext(filename)[0],
            original_filename=filename,
            file_type=ext,
            size_bytes=int(getattr(file_obj, 'size', len(file_bytes)) or len(file_bytes)),
            r2_key=str(info.get('key')),
            status='processing' if analyze else 'uploaded',
        )

        if analyze:
            self._analyze_review_contract(rc, file_bytes)

        return Response({'success': True, 'review_contract': ReviewContractDetailSerializer(rc).data}, status=status.HTTP_201_CREATED)

    def _analyze_review_contract(self, rc: ReviewContract, file_bytes: bytes):
        try:
            rc.status = 'processing'
            rc.error_message = ''
            rc.save(update_fields=['status', 'error_message', 'updated_at'])

            text = extract_text_with_ocr_fallback(file_bytes, rc.original_filename)
            if not (text or '').strip():
                raise ValueError(
                    'No text could be extracted from this document. '
                    'If this is a scanned PDF, OCR is required (install tesseract) or configure GEMINI_API_KEY for OCR.'
                )
            rc.extracted_text = text

            # Detect contract type
            contract_type = detect_contract_type(text, rc.original_filename)
            rc.contract_type = contract_type

            embedding = generate_voyage_embedding(text)
            if embedding is not None:
                rc.embedding = embedding

            analysis, review_text = gemini_extract_and_review(text, filename=rc.original_filename)
            if not analysis:
                analysis = naive_fallback_extract(text)

                # Surface a helpful warning when we are in basic-mode extraction.
                if not (getattr(settings, 'GEMINI_API_KEY', '') or '').strip():
                    rc.error_message = (
                        'AI extraction is not configured (GEMINI_API_KEY is missing). '
                        'Showing basic extraction only; results may be limited.'
                    )

            analysis = normalize_analysis_shape(analysis or {})

            # Attach lightweight debug metadata for the frontend/report.
            analysis.setdefault('_meta', {})
            if isinstance(analysis.get('_meta'), dict):
                analysis['_meta'].update({
                    'text_chars': len(text or ''),
                    'gemini_configured': bool((getattr(settings, 'GEMINI_API_KEY', '') or '').strip()),
                    'voyage_configured': bool((getattr(settings, 'VOYAGE_API_KEY', '') or '').strip()),
                })

            tenant_id = str(getattr(rc, 'tenant_id', '') or '')
            if tenant_id:
                analysis = attach_clause_matches(tenant_id, analysis)

            analysis['analysis_summary'] = compute_risk_score(analysis)

            rc.analysis = analysis or {}
            rc.review_text = review_text or ''
            rc.review_status = 'pending_review'  # Always start as pending review

            rc.status = 'ready'
            rc.save(update_fields=['status', 'error_message', 'extracted_text', 'embedding', 'analysis', 'review_text', 'contract_type', 'review_status', 'updated_at'])

        except Exception as e:
            rc.status = 'failed'
            rc.error_message = str(e)
            rc.save(update_fields=['status', 'error_message', 'updated_at'])

    @action(detail=True, methods=['post'], url_path='analyze')
    def analyze(self, request, pk=None):
        rc = self.get_object()
        # Re-analysis rewrites extracted_text/analysis and resets review_status
        # to 'pending_review', discarding a colleague's decision. Uploader only.
        denied = self._require_owner(rc, 're-analyze')
        if denied is not None:
            return denied
        try:
            r2 = R2StorageService()
            file_bytes = r2.get_file_bytes(rc.r2_key)
            self._analyze_review_contract(rc, file_bytes)
            return Response({'success': True, 'review_contract': ReviewContractDetailSerializer(rc).data}, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'success': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['get'], url_path='url')
    def presigned_url(self, request, pk=None):
        rc = self.get_object()
        # Prefer API proxy URL so frontend does not hit R2 directly (avoids bucket CORS issues).
        # Keep direct_url for debugging/migrations where needed.
        proxy_url = request.build_absolute_uri(f"/api/v1/review-contracts/{rc.pk}/download/")
        direct_url = None
        try:
            r2 = R2StorageService()
            direct_url = r2.generate_presigned_url(rc.r2_key, expiration=3600)
        except Exception:
            direct_url = None

        return Response(
            {
                'success': True,
                'url': proxy_url,
                'proxy_url': proxy_url,
                'direct_url': direct_url,
                'expires_in': 3600,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['get'], url_path='download')
    def download(self, request, pk=None):
        """Download the original uploaded contract file."""
        rc = self.get_object()
        r2 = R2StorageService()

        file_bytes = r2.get_file_bytes(rc.r2_key)
        if not file_bytes:
            return Response({'success': False, 'error': 'File not found.'}, status=status.HTTP_404_NOT_FOUND)

        filename = (rc.original_filename or rc.title or 'contract').strip() or 'contract'
        content_type, _ = mimetypes.guess_type(filename)
        content_type = content_type or 'application/octet-stream'

        bio = io.BytesIO(file_bytes)
        return FileResponse(bio, as_attachment=True, filename=filename, content_type=content_type)

    def _build_report_text(self, rc: ReviewContract) -> str:
        a = rc.analysis or {}
        parties = a.get('parties') or []
        summary = a.get('summary') or ''
        insights = a.get('insights') or []
        obligations = a.get('obligations') or []
        suggestions = a.get('suggestions') or []

        lines = []
        lines.append('LAWFLOW')
        lines.append('Contract Review Report')
        lines.append('')
        lines.append(f"Document: {rc.title or rc.original_filename}")
        lines.append(f"Generated: {timezone.now().strftime('%Y-%m-%d %H:%M UTC')}")
        lines.append('')

        if parties:
            lines.append('Parties')
            for p in parties:
                if isinstance(p, dict):
                    n = p.get('name')
                    r = p.get('role')
                    if n:
                        lines.append(f"- {n}{(' (' + str(r) + ')') if r else ''}")
            lines.append('')

        if summary:
            lines.append('Summary')
            lines.append(str(summary).strip())
            lines.append('')

        if obligations:
            lines.append('Obligations')
            for o in obligations:
                if isinstance(o, dict):
                    lines.append(f"- {o.get('party','')}: {o.get('obligation','')}")
            lines.append('')

        if insights:
            lines.append('Insights')
            for i in insights:
                if isinstance(i, dict):
                    lines.append(f"- {i.get('text','')}")
                else:
                    lines.append(f"- {i}")
            lines.append('')

        if suggestions:
            lines.append('Suggestions')
            for s in suggestions:
                if isinstance(s, dict):
                    title = s.get('title') or 'Suggestion'
                    text = s.get('text') or ''
                    lines.append(f"- {title}: {text}")
            lines.append('')

        if rc.review_text:
            lines.append('Reviewer Notes')
            lines.append(rc.review_text.strip())
            lines.append('')

        return "\n".join(lines).strip() + "\n"

    @action(detail=True, methods=['get'], url_path='report-txt')
    def report_txt(self, request, pk=None):
        rc = self.get_object()
        text = self._build_report_text(rc)
        filename = f"{(rc.title or 'lawflow_report').strip().replace(' ', '_')}_review.txt"
        resp = HttpResponse(text, content_type='text/plain; charset=utf-8')
        resp['Content-Disposition'] = f'attachment; filename="{filename}"'
        return resp

    @action(detail=True, methods=['get'], url_path='report-pdf')
    def report_pdf(self, request, pk=None):
        rc = self.get_object()
        text = self._build_report_text(rc)

        from io import BytesIO
        import textwrap
        from reportlab.pdfgen import canvas
        from reportlab.lib.pagesizes import LETTER
        from reportlab.lib.units import inch

        buffer = BytesIO()
        c = canvas.Canvas(buffer, pagesize=LETTER)
        width, height = LETTER

        left = 0.75 * inch
        top = height - 0.75 * inch
        bottom = 0.75 * inch

        text_obj = c.beginText(left, top)
        text_obj.setFont('Helvetica', 11)

        max_chars = 110
        for line in (text or '').splitlines():
            wrapped = textwrap.wrap(line, width=max_chars) or ['']
            for wl in wrapped:
                if text_obj.getY() <= bottom:
                    c.drawText(text_obj)
                    c.showPage()
                    text_obj = c.beginText(left, top)
                    text_obj.setFont('Helvetica', 11)
                text_obj.textLine(wl)

        c.drawText(text_obj)
        c.save()
        buffer.seek(0)

        filename = f"{(rc.title or 'lawflow_report').strip().replace(' ', '_')}_review.pdf"
        return FileResponse(buffer, as_attachment=True, filename=filename, content_type='application/pdf')

    @action(detail=True, methods=['post'], url_path='accept')
    def accept_review(self, request, pk=None):
        """Accept the reviewed contract"""
        rc = self.get_object()
        user = request.user
        
        serializer = ReviewAcceptanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        notes = serializer.validated_data.get('notes', '').strip()
        
        rc.review_status = 'accepted'
        rc.review_notes = notes
        rc.reviewer_id = getattr(user, 'user_id', None)
        rc.reviewed_at = timezone.now()
        rc.save(update_fields=['review_status', 'review_notes', 'reviewer_id', 'reviewed_at', 'updated_at'])
        
        return Response({
            'success': True,
            'message': 'Contract accepted successfully',
            'review_contract': ReviewContractDetailSerializer(rc).data
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='reject')
    def reject_review(self, request, pk=None):
        """Reject the reviewed contract with reasons"""
        rc = self.get_object()
        user = request.user
        
        serializer = ReviewRejectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        notes = serializer.validated_data.get('notes', '').strip()
        suggested_changes = serializer.validated_data.get('suggested_changes', [])
        
        # Store rejection reason and suggested changes in review_notes
        rejection_text = f"REJECTED - Reason: {notes}"
        if suggested_changes:
            rejection_text += f"\n\nSuggested Changes:\n" + "\n".join(f"- {change}" for change in suggested_changes)
        
        rc.review_status = 'rejected'
        rc.review_notes = rejection_text
        rc.reviewer_id = getattr(user, 'user_id', None)
        rc.reviewed_at = timezone.now()
        rc.save(update_fields=['review_status', 'review_notes', 'reviewer_id', 'reviewed_at', 'updated_at'])
        
        return Response({
            'success': True,
            'message': 'Contract rejected successfully',
            'review_contract': ReviewContractDetailSerializer(rc).data
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='flag-issues')
    def flag_issues(self, request, pk=None):
        """Flag issues in the contract for review"""
        rc = self.get_object()
        user = request.user
        
        issues = request.data.get('issues', [])
        if not issues:
            return Response({
                'success': False,
                'error': 'Please provide at least one issue'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        notes = f"Issues Flagged: {len(issues)} issue(s) identified\n"
        notes += "\n".join(f"- {issue}" for issue in issues)
        
        rc.review_status = 'flags_raised'
        rc.review_notes = notes
        rc.reviewer_id = getattr(user, 'user_id', None)
        rc.reviewed_at = timezone.now()
        rc.save(update_fields=['review_status', 'review_notes', 'reviewer_id', 'reviewed_at', 'updated_at'])
        
        return Response({
            'success': True,
            'message': f'Flagged {len(issues)} issue(s)',
            'review_contract': ReviewContractDetailSerializer(rc).data
        }, status=status.HTTP_200_OK)

    # ------------------------------------------------------------------
    # Review comments
    #
    # Nested under the review detail route so that `self.get_object()` applies
    # `get_queryset()` tenant/owner scoping to the parent before any comment is
    # read or written. A review outside the caller's scope 404s here, exactly as
    # it does for every other detail action on this viewset.
    # ------------------------------------------------------------------

    @action(detail=True, methods=['get', 'post'], url_path='comments', parser_classes=COMMENT_PARSERS)
    def comments(self, request, pk=None):
        """List (GET) or create (POST) comments on a review contract."""
        rc = self.get_object()

        if request.method.upper() == 'POST':
            user = request.user
            user_id = getattr(user, 'user_id', None)
            if not user_id:
                return Response({'success': False, 'error': 'Missing user id'}, status=status.HTTP_400_BAD_REQUEST)

            serializer = ReviewCommentCreateSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            body = (serializer.validated_data.get('body') or '').strip()
            if not body:
                return Response({'success': False, 'error': 'Comment body cannot be empty.'}, status=status.HTTP_400_BAD_REQUEST)
            # NOT stripped: anchor_text must stay verbatim so the frontend can
            # match it against the exact document selection.
            anchor_text = serializer.validated_data.get('anchor_text') or ''

            comment = ReviewComment.objects.create(
                review_contract=rc,
                tenant_id=rc.tenant_id,
                author_id=user_id,
                author_name=resolve_author_display_name(user_id, getattr(user, 'email', '') or ''),
                body=body,
                anchor_text=anchor_text,
            )
            return Response(
                {'success': True, 'comment': ReviewCommentSerializer(comment).data},
                status=status.HTTP_201_CREATED,
            )

        qs = rc.comments.all().order_by('created_at')
        return Response(
            {'success': True, 'comments': ReviewCommentSerializer(qs, many=True).data},
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True,
        methods=['patch', 'delete'],
        url_path=f'comments/(?P<comment_id>{UUID_RE})',
        parser_classes=COMMENT_PARSERS,
    )
    def comment_detail(self, request, pk=None, comment_id=None):
        """Update (PATCH) or delete (DELETE) a single comment."""
        rc = self.get_object()

        # Always look the comment up *through* the authorised parent.
        comment = rc.comments.filter(pk=comment_id).first()
        if comment is None:
            return Response({'success': False, 'error': 'Comment not found.'}, status=status.HTTP_404_NOT_FOUND)

        user_id = getattr(request.user, 'user_id', None)

        if request.method.upper() == 'DELETE':
            # `user_id` is a str from the JWT claims; `author_id` is a UUID.
            if not user_id or str(comment.author_id) != str(user_id):
                return Response(
                    {'success': False, 'error': 'Only the comment author can delete this comment.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            comment.delete()
            return Response({'success': True}, status=status.HTTP_200_OK)

        serializer = ReviewCommentUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        update_fields = []
        # Check membership in request.data so an absent key is never coerced
        # into a value (form parsers render a missing boolean as False).
        if 'body' in request.data and 'body' in serializer.validated_data:
            # Reviews are now readable tenant-wide, so a colleague can reach this
            # endpoint. Rewriting someone else's words is never theirs to do;
            # `resolved` stays open because resolving a thread is collaborative.
            if not user_id or str(comment.author_id) != str(user_id):
                return Response(
                    {'success': False, 'error': 'Only the comment author can edit this comment.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            body = (serializer.validated_data.get('body') or '').strip()
            if not body:
                return Response({'success': False, 'error': 'Comment body cannot be empty.'}, status=status.HTTP_400_BAD_REQUEST)
            comment.body = body
            update_fields.append('body')
        if 'resolved' in request.data and 'resolved' in serializer.validated_data:
            comment.resolved = bool(serializer.validated_data.get('resolved'))
            update_fields.append('resolved')

        if update_fields:
            comment.save(update_fields=update_fields + ['updated_at'])

        return Response(
            {'success': True, 'comment': ReviewCommentSerializer(comment).data},
            status=status.HTTP_200_OK,
        )

    def update(self, request, *args, **kwargs):
        # PUT/PATCH on the review record itself can rewrite title/status/
        # review_status. Reads are tenant-wide; edits to the record stay with the
        # uploader, exactly as before this endpoint was widened.
        denied = self._require_owner(self.get_object(), 'edit')
        if denied is not None:
            return denied
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        denied = self._require_owner(self.get_object(), 'edit')
        if denied is not None:
            return denied
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        rc = self.get_object()
        # Irreversible: drops the row, its comment thread (CASCADE) and the
        # stored file. Uploader only.
        denied = self._require_owner(rc, 'delete')
        if denied is not None:
            return denied
        try:
            r2 = R2StorageService()
            r2.delete_file(rc.r2_key)
        except Exception:
            pass
        return super().destroy(request, *args, **kwargs)


# ----------------------------------------------------------------------------
# List-cache invalidation
#
# Hung off the model rather than off each action, because every way a review
# reaches or leaves the list ends in a save or a delete: upload (`create`),
# re-analysis (`analyze`), the accept / reject / flag-issues decisions, `update`
# / `partial_update`, `destroy`, and any row written directly through the ORM
# from outside this viewset. One receiver covers all of them and cannot be
# forgotten when a new action is added.
#
# Registration is safe here: the cache is only ever populated by `list` above,
# so this module is necessarily imported before any entry can exist.
#
# The one writer this cannot see is `contracts.Contract.delete()`, which nulls
# `review_contracts.contract_id` through `on_delete=SET_NULL` - a queryset
# UPDATE that emits no per-row signal. REVIEW_LIST_CACHE_TTL bounds that.
# ----------------------------------------------------------------------------

@receiver(post_save, sender=ReviewContract, dispatch_uid='reviews.invalidate_list_on_save')
@receiver(post_delete, sender=ReviewContract, dispatch_uid='reviews.invalidate_list_on_delete')
def _invalidate_review_list_cache(sender, instance, **kwargs):
    invalidate_review_list_cache(getattr(instance, 'tenant_id', None))
