"""Runtime credential retrieval via Google Cloud Secret Manager."""

from __future__ import annotations

from typing import Any

try:
    from google.cloud import secretmanager
except ImportError:  # pragma: no cover - optional gcp dependency
    secretmanager = None  # type: ignore[assignment]


def fetch_secret_payload(
    secret_name: str,
    env_fallback: str | None = None,
    *,
    client: Any = None,
) -> str:
    """Fetch a UTF-8 secret payload from Secret Manager or fall back when unconfigured.

    Args:
        secret_name: Secret Manager resource version name (for example,
            ``projects/<project>/secrets/<name>/versions/latest``). When non-empty,
            Secret Manager is always queried and ``env_fallback`` is ignored.
        env_fallback: Optional fallback secret string used only when ``secret_name``
            is blank or whitespace.
        client: Optional pre-constructed Secret Manager client for unit tests.

    Returns:
        The non-empty UTF-8 secret payload string.

    Raises:
        RuntimeError: If Secret Manager access fails, returns an empty payload, or
            both ``secret_name`` and ``env_fallback`` are blank.
    """
    clean_name = secret_name.strip() if secret_name else ""
    if clean_name:
        sm_client = client
        if sm_client is None:
            if secretmanager is None:
                raise RuntimeError(
                    "google-cloud-secret-manager is not installed; install the 'gcp' "
                    "optional dependencies to use Secret Manager."
                )
            sm_client = secretmanager.SecretManagerServiceClient()

        try:
            response = sm_client.access_secret_version(request={"name": clean_name})
        except Exception as exc:
            raise RuntimeError(
                f"Failed to access Secret Manager secret '{clean_name}': {exc}"
            ) from exc

        payload_obj = getattr(response, "payload", None)
        raw_data = getattr(payload_obj, "data", None)
        if isinstance(raw_data, (bytes, bytearray)):
            decoded = bytes(raw_data).decode("utf-8")
        elif isinstance(raw_data, str):
            decoded = raw_data
        else:
            raise RuntimeError(
                f"Secret '{clean_name}' returned an unexpected payload type: "
                f"{type(raw_data).__name__}."
            )

        cleaned = decoded.strip()
        if not cleaned:
            raise RuntimeError(f"Secret '{clean_name}' returned an empty payload.")
        return cleaned

    fallback = env_fallback.strip() if env_fallback is not None else ""
    if fallback:
        return fallback

    raise RuntimeError(
        "No Secret Manager secret name was configured and no non-empty fallback "
        "value was provided."
    )
