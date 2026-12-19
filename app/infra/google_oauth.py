from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


class GoogleOAuthError(RuntimeError):
    """Raised when exchanging a Google OAuth2 authorization code or loading userinfo fails."""


def build_google_auth_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
) -> str:
    """Build the Google OAuth2 authorization redirect URL.

    Args:
        client_id: Configured Google OAuth2 client identifier.
        redirect_uri: Callback URI registered with Google OAuth2.
        state: Signed CSRF state token.

    Returns:
        Full Google authorization redirect URL string.
    """
    params = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "prompt": "select_account",
        }
    )
    return f"{GOOGLE_AUTH_URL}?{params}"


async def exchange_code_for_userinfo(
    *,
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Exchange a Google OAuth2 authorization code for an OpenID userinfo dict.

    Args:
        code: Authorization code received on the OAuth callback.
        client_id: Configured Google OAuth2 client identifier.
        client_secret: Configured Google OAuth2 client secret.
        redirect_uri: Callback URI matching the authorization request.
        timeout: HTTP timeout in seconds for token and userinfo calls.

    Returns:
        Validated JSON object returned by Google's userinfo endpoint.

    Raises:
        GoogleOAuthError: On HTTP/network errors, non-200 status codes, invalid JSON,
            missing access token, or non-dict payloads.
    """
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            token_resp = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
            if token_resp.status_code != 200:
                logger.warning(
                    "Google OAuth token exchange failed: status=%s body=%s",
                    token_resp.status_code,
                    token_resp.text[:300],
                )
                raise GoogleOAuthError("Falha ao trocar código OAuth no Google.")
            token_data = token_resp.json()
            if not isinstance(token_data, dict):
                raise GoogleOAuthError("Resposta OAuth inválida do Google.")
            access_token = token_data.get("access_token")
            if not isinstance(access_token, str) or not access_token:
                raise GoogleOAuthError("Resposta OAuth do Google sem access_token.")

            user_resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if user_resp.status_code != 200:
                logger.warning(
                    "Google OAuth userinfo failed: status=%s body=%s",
                    user_resp.status_code,
                    user_resp.text[:300],
                )
                raise GoogleOAuthError("Falha ao consultar perfil do usuário no Google.")
            user_info = user_resp.json()
            if not isinstance(user_info, dict):
                raise GoogleOAuthError("Perfil OAuth inválido retornado pelo Google.")
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Google OAuth HTTP/JSON error: %s", exc)
        raise GoogleOAuthError(f"Erro de comunicação com Google OAuth2: {exc}") from exc

    return user_info
