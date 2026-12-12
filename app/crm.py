import os
from collections.abc import Callable
from urllib.parse import quote

import httpx

from .integrations import NETWORK_ERRORS, IntegrationError, retryable_status
from .schemas import ExtractedData


_CONTACTS_PATH = "/crm/v3/objects/contacts"


class CRMError(IntegrationError):
    """A HubSpot contact operation failed."""


def _contact_id(response: httpx.Response) -> str:
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        raise CRMError("HubSpot returned an invalid contact response.") from None

    contact_id = result.get("id") if isinstance(result, dict) else None
    if type(contact_id) is int and contact_id > 0:
        return str(contact_id)
    if isinstance(contact_id, str) and contact_id.strip() not in {"", ".", ".."}:
        return contact_id.strip()
    raise CRMError("HubSpot returned an invalid contact ID.")


def upsert_contact(
    data: ExtractedData, *, check_ownership: Callable[[], None] | None = None
) -> str | None:
    email = (data.email or "").strip()
    if not email:
        return None

    token = os.getenv("HUBSPOT_ACCESS_TOKEN", "").strip()
    if not token:
        raise CRMError("HUBSPOT_ACCESS_TOKEN is required to sync a contact.")
    if not token.isascii() or not token.isprintable():
        raise CRMError("The HubSpot access token is invalid.")

    first_name, _, last_name = (data.name or "").strip().partition(" ")
    fields = {
        "email": email,
        "firstname": first_name,
        "lastname": last_name,
        "phone": data.phone,
        "company": data.company,
        "jobtitle": data.job_title,
    }
    body = {"properties": {key: value.strip() for key, value in fields.items() if value and value.strip()}}
    lookup_path = f"{_CONTACTS_PATH}/{quote(email, safe='')}"
    lookup_params = {"idProperty": "email"}

    try:
        with httpx.Client(
            base_url="https://api.hubapi.com",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15.0,
            transport=httpx.HTTPTransport(retries=0),
            event_hooks={"request": [lambda request: check_ownership()]} if check_ownership else None,
        ) as client:
            lookup = client.get(lookup_path, params=lookup_params)
            if lookup.status_code == 404:
                created = client.post(_CONTACTS_PATH, json=body)
                if created.status_code != 409:
                    return _contact_id(created)
                lookup = client.get(lookup_path, params=lookup_params)

            contact_id = _contact_id(lookup)
            update_path = f"{_CONTACTS_PATH}/{quote(contact_id, safe='')}"
            return _contact_id(client.patch(update_path, json=body))
    except httpx.HTTPStatusError as error:
        status_code = error.response.status_code
        if status_code in (401, 403):
            raise CRMError(f"HubSpot denied access (HTTP {status_code}).") from None
        raise CRMError(
            f"HubSpot contact request failed (HTTP {status_code}).",
            retryable=retryable_status(status_code),
        ) from None
    except httpx.TimeoutException:
        raise CRMError("HubSpot contact request timed out.", retryable=True) from None
    except NETWORK_ERRORS:
        raise CRMError("HubSpot connection failed.", retryable=True) from None
    except (httpx.RequestError, httpx.InvalidURL):
        raise CRMError("HubSpot contact request failed.") from None
