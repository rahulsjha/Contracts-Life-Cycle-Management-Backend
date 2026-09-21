"""Declarative schema for tenant-scoped workspace settings.

The settings screen carries far more configuration than the five real columns
on `TenantModel` (`name`, `gst_number`, `registration_number`,
`registered_address`, plus `domain`). Everything else lives in the existing
`TenantModel.metadata` JSONField, namespaced so the settings feature can never
clobber whatever else a deployment keeps in `metadata`:

    metadata = {
        ...anything already there is left untouched...,
        "settings": {
            "<section key>": {"<whitelisted field>": <coerced value>, ...},
            ...
        },
    }

Two rules keep `metadata` from degenerating into a dumping ground:

1. Only the section keys in `SECTION_FIELDS` are writable, and within a
   section only the fields declared there. An unknown section or field is a
   400, not a silent drop - a typo in a client payload should be loud.
2. Every value is coerced/validated by type here, with length caps, so a
   client cannot park a megabyte of arbitrary JSON in a tenant row.

Writes are *per section*: a PATCH naming `organization` merges into
`metadata['settings']['organization']` and leaves the other seven sections
byte-for-byte alone. That is what stops two sections saved from two browser
tabs from overwriting each other's keys.

Reads are sparse on purpose: only keys that were actually stored come back
(plus the column-backed organization fields, which always do). The client
merges the response over its own defaults, so a default that changes in the UI
does not need a matching backend deploy.
"""

from __future__ import annotations

import uuid


# --- field types -------------------------------------------------------------
#
# Each entry in a section is (kind, **constraints). `kind` picks the coercer in
# `_coerce_value` below.

STR = 'str'
BOOL = 'bool'
INT = 'int'
STR_LIST = 'str_list'
UUID_LIST = 'uuid_list'
BOOL_MATRIX = 'bool_matrix'

MAX_STR_LEN = 1024
MAX_LIST_ITEMS = 64
MAX_MATRIX_ROWS = 64
MAX_MATRIX_COLS = 16


# --- section definitions ------------------------------------------------------
#
# Field names mirror the settings screen's own state, snake_cased. The four
# organization fields listed in `COLUMN_BACKED_FIELDS` are *not* stored in
# metadata; they are promoted to the real `TenantModel` columns that
# `/api/auth/me/` already reads, so the settings screen and the profile
# endpoint can never disagree about the company's legal identity.

SECTION_FIELDS: dict[str, dict[str, tuple]] = {
    'organization': {
        'company_name': (STR,),
        'business_unit': (STR,),
        'legal_entity_name': (STR,),
        'gst_number': (STR,),
        'cin': (STR,),
        'registered_address': (STR,),
        'timezone': (STR,),
        'language': (STR,),
        'date_format': (STR,),
        'currency': (STR,),
    },
    'user_access': {
        'permissions': (BOOL_MATRIX,),
        'sso_enabled': (BOOL,),
        'sso_provider': (STR,),
        'sso_metadata_url': (STR,),
        'mfa_enforced': (BOOL,),
        'session_timeout_minutes': (INT, 1, 10080),
    },
    'contract_config': {
        'numbering_prefix': (STR,),
        'numbering_format': (STR,),
        'default_template': (STR,),
        'approval_stages': (STR_LIST,),
        'clause_categories': (STR_LIST,),
        'ai_draft_enabled': (BOOL,),
        'ai_clause_suggest': (BOOL,),
        'auto_versioning': (BOOL,),
        'require_approval_on_amend': (BOOL,),
        # Consumed by `ContractSubmitView` as the tenant-wide fallback approver
        # list when a submit request does not name approvers itself.
        'default_approver_ids': (UUID_LIST,),
    },
    'ai_review': {
        'review_sensitivity': (INT, 0, 100),
        'risk_threshold_high': (INT, 0, 100),
        'risk_threshold_medium': (INT, 0, 100),
        'compliance_checks': (STR_LIST,),
        'auto_redline': (BOOL,),
        'redline_style': (STR,),
        'ai_model': (STR,),
        'language_detect': (BOOL,),
        'extract_party_data': (BOOL,),
        'flag_unusual_terms': (BOOL,),
    },
    'esignature': {
        'signing_order': (STR,),
        'reminder_enabled': (BOOL,),
        'reminder_frequency_days': (INT, 1, 365),
        'expiry_days': (INT, 1, 3650),
        'declined_auto_void': (BOOL,),
        'certify_completed': (BOOL,),
    },
    'storage_retention': {
        'storage_provider': (STR,),
        'account_name': (STR,),
        'container_name': (STR,),
        'retention_years': (INT, 0, 100),
        'archive_after_years': (INT, 0, 100),
        'auto_delete_expired': (BOOL,),
        'backup_enabled': (BOOL,),
        'backup_frequency': (STR,),
        'backup_retention_days': (INT, 0, 3650),
    },
    'notifications': {
        'expiry_alert': (BOOL,),
        'expiry_days_before': (INT, 0, 3650),
        'approval_required': (BOOL,),
        'approval_completed': (BOOL,),
        'approval_rejected': (BOOL,),
        'signing_complete': (BOOL,),
        'signing_declined': (BOOL,),
        'contract_uploaded': (BOOL,),
        'ai_review_ready': (BOOL,),
        'email_digest': (BOOL,),
        'digest_frequency': (STR,),
        'in_app_enabled': (BOOL,),
        'slack_enabled': (BOOL,),
        'slack_webhook_url': (STR,),
        'teams_enabled': (BOOL,),
        'teams_webhook_url': (STR,),
    },
    'audit_compliance': {
        'audit_retention_days': (INT, 0, 36500),
        'immutable_logs': (BOOL,),
        'gdpr_enabled': (BOOL,),
        'ccpa_enabled': (BOOL,),
        'hipaa_enabled': (BOOL,),
        'data_residency': (STR,),
        'pii_masking': (BOOL,),
        'right_to_erase': (BOOL,),
    },
}

SECTION_KEYS = tuple(SECTION_FIELDS.keys())

# Organization fields that live in real columns rather than in `metadata`.
# Keyed by the settings field name -> `TenantModel` column name.
COLUMN_BACKED_FIELDS = {
    'company_name': 'name',
    'gst_number': 'gst_number',
    'cin': 'registration_number',
    'registered_address': 'registered_address',
}

# Sections whose contents describe who may do what. Writing these is an
# authorization change, so it is gated to admin-like callers even though every
# tenant member may read them (the screen renders the matrix read-only for
# non-admins already).
ADMIN_ONLY_SECTIONS = frozenset({'user_access'})

# Where the per-section blobs live inside `TenantModel.metadata`.
METADATA_ROOT_KEY = 'settings'


class SettingsValidationError(ValueError):
    """Raised with a `{field: message}` payload for a 400 response."""

    def __init__(self, errors: dict):
        self.errors = errors
        super().__init__(str(errors))


def _coerce_value(field: str, spec: tuple, raw):
    kind = spec[0]

    if kind == STR:
        if raw is None:
            return ''
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise SettingsValidationError({field: 'Expected a string.'})
        value = str(raw)
        if len(value) > MAX_STR_LEN:
            raise SettingsValidationError(
                {field: f'Too long (max {MAX_STR_LEN} characters).'}
            )
        return value

    if kind == BOOL:
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().lower() in ('true', 'false'):
            return raw.strip().lower() == 'true'
        raise SettingsValidationError({field: 'Expected a boolean.'})

    if kind == INT:
        # `True` is an int in Python; reject it explicitly so a stray boolean
        # does not silently become 1.
        if isinstance(raw, bool):
            raise SettingsValidationError({field: 'Expected a number.'})
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            raise SettingsValidationError({field: 'Expected a number.'})
        low, high = spec[1], spec[2]
        if value < low or value > high:
            raise SettingsValidationError(
                {field: f'Must be between {low} and {high}.'}
            )
        return value

    if kind == STR_LIST:
        if not isinstance(raw, (list, tuple)):
            raise SettingsValidationError({field: 'Expected a list of strings.'})
        if len(raw) > MAX_LIST_ITEMS:
            raise SettingsValidationError(
                {field: f'Too many entries (max {MAX_LIST_ITEMS}).'}
            )
        out = []
        for entry in raw:
            if isinstance(entry, bool) or not isinstance(entry, (str, int, float)):
                raise SettingsValidationError({field: 'Expected a list of strings.'})
            text = str(entry).strip()
            if len(text) > MAX_STR_LEN:
                raise SettingsValidationError(
                    {field: f'Entry too long (max {MAX_STR_LEN} characters).'}
                )
            if text:
                out.append(text)
        return out

    if kind == UUID_LIST:
        if not isinstance(raw, (list, tuple)):
            raise SettingsValidationError({field: 'Expected a list of ids.'})
        if len(raw) > MAX_LIST_ITEMS:
            raise SettingsValidationError(
                {field: f'Too many entries (max {MAX_LIST_ITEMS}).'}
            )
        out = []
        for entry in raw:
            try:
                out.append(str(uuid.UUID(str(entry).strip())))
            except (TypeError, ValueError, AttributeError):
                raise SettingsValidationError({field: f'"{entry}" is not a valid id.'})
        # Preserve caller order, drop duplicates.
        seen = set()
        deduped = []
        for entry in out:
            if entry not in seen:
                seen.add(entry)
                deduped.append(entry)
        return deduped

    if kind == BOOL_MATRIX:
        if not isinstance(raw, dict):
            raise SettingsValidationError({field: 'Expected an object of rows.'})
        if len(raw) > MAX_MATRIX_ROWS:
            raise SettingsValidationError(
                {field: f'Too many rows (max {MAX_MATRIX_ROWS}).'}
            )
        matrix = {}
        for row, cols in raw.items():
            row_key = str(row)[:MAX_STR_LEN]
            if not isinstance(cols, dict):
                raise SettingsValidationError(
                    {field: f'Row "{row_key}" must be an object of booleans.'}
                )
            if len(cols) > MAX_MATRIX_COLS:
                raise SettingsValidationError(
                    {field: f'Row "{row_key}" has too many columns (max {MAX_MATRIX_COLS}).'}
                )
            matrix[row_key] = {
                str(col)[:MAX_STR_LEN]: bool(val) for col, val in cols.items()
            }
        return matrix

    raise SettingsValidationError({field: 'Unsupported field type.'})


def coerce_section(section: str, values) -> dict:
    """Validate and coerce one section's payload.

    Raises `SettingsValidationError` on an unknown section, a non-object
    payload, an unknown field, or a value of the wrong shape.
    """
    fields = SECTION_FIELDS.get(section)
    if fields is None:
        raise SettingsValidationError(
            {'section': f'Unknown settings section "{section}". '
                        f'Known sections: {", ".join(SECTION_KEYS)}.'}
        )
    if not isinstance(values, dict):
        raise SettingsValidationError(
            {section: 'Expected an object of settings values.'}
        )

    unknown = sorted(set(values) - set(fields))
    if unknown:
        raise SettingsValidationError(
            {section: f'Unknown field(s): {", ".join(unknown)}.'}
        )

    cleaned = {}
    errors = {}
    for field, raw in values.items():
        try:
            cleaned[field] = _coerce_value(field, fields[field], raw)
        except SettingsValidationError as exc:
            errors.update(exc.errors)

    # `company_name` lands on `TenantModel.name`, which is NOT NULL and unique.
    # Storing a blank one would hit the database constraint and surface as a
    # uniqueness conflict, which is the wrong thing to tell the user.
    if section == 'organization' and 'company_name' in cleaned:
        if not str(cleaned['company_name']).strip():
            errors['company_name'] = 'Company name is required.'
        else:
            cleaned['company_name'] = str(cleaned['company_name']).strip()

    if errors:
        raise SettingsValidationError({section: errors})
    return cleaned


def read_settings(tenant) -> dict:
    """Build the sparse settings document for `tenant`.

    Column-backed organization fields are always present (possibly empty
    strings); everything else appears only if it has been written.
    """
    metadata = tenant.metadata if isinstance(tenant.metadata, dict) else {}
    stored = metadata.get(METADATA_ROOT_KEY)
    stored = stored if isinstance(stored, dict) else {}

    sections = {}
    for key in SECTION_KEYS:
        blob = stored.get(key)
        section = dict(blob) if isinstance(blob, dict) else {}
        # Drop anything that is no longer a declared field so a stale blob
        # cannot leak back out through the API.
        section = {k: v for k, v in section.items() if k in SECTION_FIELDS[key]}
        sections[key] = section

    for field, column in COLUMN_BACKED_FIELDS.items():
        sections['organization'][field] = getattr(tenant, column, None) or ''

    return sections
