# Single shared-password login for Mainsail
#
# Copyright (C) 2026 Nicholas Karr
#
# This file may be distributed under the terms of the GNU GPLv3 license
#
# One shared password for Mainsail, the only way to log in to Moonraker.
# This is a core component, so it runs even without a [simple_password_auth]
# section. See deps/mainsail's src/store/auth/, TheLoginDialog.vue and
# biokalico_extras/README.md.
#
# How it works:
#  - Registers the fixed user USERNAME with the configured password in
#    authorization's own user table, and removes every other user account.
#    Mainsail logs in through the normal /access/login endpoint.
#  - Sets force_logins and force_login_bypass_trusted on the authorization
#    component.
#  - local_bypass (default True) lets [authorization] trusted_clients skip
#    the password. Requests that came through a Cloudflare Tunnel still need
#    it, because they arrive from localhost (see CF_HEADERS in
#    authorization.py).
#  - Serves the login-screen hint at /server/simple_password_auth/hint, which
#    needs no login.
#  - API key requests (crowsnest, scripts) are unaffected.
#  - Lab sign-in (12-17): a person signed in to the lab opens Mainsail from the
#    machine's page without the password. The lab signs a one-time key
#    v1.<machine>.<expiry>.<person>.<nonce>.<sig>, sig = HMAC-SHA256 over
#    "v1|machine|expiry|person|nonce" with lab_secret (shared only by the lab
#    and this printer), valid at most LAB_KEY_MAX_S seconds and once.
#    /lab-open.html (deps/mainsail public/) posts it to
#    /server/simple_password_auth/lab_login, which answers the same tokens a
#    password login does. Without lab_secret the endpoint refuses everything.
#
# A blank or missing password is replaced with a random one on first start
# and written back into the config file, adding the section if needed.
#
# A password change logs out existing sessions by clearing the user's
# jwt_secret/jwk_id, as Authorization._handle_logout does. Restarts without
# a change keep sessions.
#
# Relies on these Moonraker internals: authorization coming before this
# component in CORE_COMPONENTS, ConfigHelper.set_option() plus
# get_source().save(), the UserInfo fields, Authorization._sync_user_table(),
# Authorization.force_login_bypass_trusted, API_USER and HASH_ITER.

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import logging
import secrets
import time
from typing import Awaitable, cast, Dict, Protocol, TYPE_CHECKING

from ..common import RequestType, UserInfo
from libnacl.sign import Signer
from .authorization import API_USER, HASH_ITER, base64url_encode

if TYPE_CHECKING:
    from ..confighelper import ConfigHelper
    from ..common import WebRequest

USERNAME = "biokalico"
LAB_KEY_MAX_S = 600


class _WritableConfigSource(Protocol):
    def save(self) -> Awaitable[bool]:
        ...


def _clean_config_string(value: str) -> str:
    # Moonraker keeps quote characters as part of a value, so strip one
    # layer of matching quotes.
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1]
    return value.strip()


class SimplePasswordAuth:
    def __init__(self, config: ConfigHelper) -> None:
        self.config = config
        self.server = config.get_server()
        # TheLoginDialog.vue trims the entered password the same way.
        self.password: str = config.get("password", "").strip()
        self.local_bypass = config.getboolean("local_bypass", True)
        self.hint: str = _clean_config_string(config.get("hint", ""))
        self.lab_secret: str = _clean_config_string(config.get("lab_secret", ""))
        self.lab_machine: str = _clean_config_string(config.get("lab_machine", ""))
        self._used_nonces: Dict[str, int] = {}
        self.server.register_endpoint(
            "/server/simple_password_auth/lab_login", RequestType.POST,
            self._handle_lab_login, auth_required=False,
        )

        self.server.register_endpoint(
            "/server/simple_password_auth/hint", RequestType.GET,
            self._handle_hint_request, auth_required=False,
        )

    async def _handle_hint_request(
        self, web_request: WebRequest
    ) -> Dict[str, str]:
        return {"password_hint": self.hint}

    def _check_lab_key(self, key: str) -> str:
        if not self.lab_secret or not self.lab_machine:
            raise ValueError("lab sign-in is not set up")
        parts = key.split(".")
        if len(parts) != 6 or parts[0] != "v1":
            raise ValueError("malformed key")
        _, machine, exp_s, person, nonce, sig = parts
        msg = "|".join(parts[:5]).encode()
        want = base64.urlsafe_b64encode(hmac.new(
            self.lab_secret.encode(), msg, hashlib.sha256).digest()).rstrip(b"=").decode()
        if not hmac.compare_digest(want, sig):
            raise ValueError("bad signature")
        now = int(time.time())
        exp = int(exp_s)
        if machine != self.lab_machine or not now < exp <= now + LAB_KEY_MAX_S:
            raise ValueError("expired or for another machine")
        self._used_nonces = {n: e for n, e in self._used_nonces.items() if e > now}
        if nonce in self._used_nonces:
            raise ValueError("key already used")
        self._used_nonces[nonce] = exp
        return person

    async def _handle_lab_login(self, web_request: WebRequest) -> Dict[str, str]:
        auth = self.server.lookup_component("authorization")
        ip = web_request.get_ip_address()
        if ip is not None and auth.check_logins_maxed(ip):
            raise self.server.error("Unauthorized, Maximum Login Attempts Reached", 401)
        try:
            person = self._check_lab_key(web_request.get_str("key"))
        except Exception as e:
            if ip is not None:
                auth.failed_logins[ip] = auth.failed_logins.get(ip, 0) + 1
            logging.info(f"simple_password_auth: lab sign-in refused ({e})")
            raise self.server.error("Invalid or expired lab key", 401)
        if ip is not None:
            auth.failed_logins.pop(ip, None)
        user_info = auth.users[USERNAME]
        if user_info.jwt_secret is None:
            private_key = Signer()
            user_info.jwt_secret = private_key.hex_seed().decode()
            user_info.jwk_id = base64url_encode(secrets.token_bytes()).decode()
            await auth._sync_user(USERNAME)
            auth.public_jwks[user_info.jwk_id] = auth._generate_public_jwk(private_key)
        else:
            private_key = auth._load_private_key(user_info.jwt_secret)
            if user_info.jwk_id is None:
                user_info.jwk_id = base64url_encode(secrets.token_bytes()).decode()
        jwk_id = user_info.jwk_id
        logging.info(f"simple_password_auth: lab sign-in for lab person {person}")
        return {
            "username": USERNAME,
            "token": auth._generate_jwt(USERNAME, jwk_id, private_key),
            "refresh_token": auth._generate_jwt(
                USERNAME, jwk_id, private_key, token_type="refresh",
                exp_time=datetime.timedelta(days=auth.login_timeout)),
            "action": "user_logged_in",
        }

    @staticmethod
    def _password_changed(existing: UserInfo, password: str) -> bool:
        # Hash with the old salt, since the salt changes on every restart.
        if not existing.salt or not existing.password:
            return True
        try:
            old_salt = bytes.fromhex(existing.salt)
        except ValueError:
            return True
        rehashed = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), old_salt, HASH_ITER
        ).hex()
        return not secrets.compare_digest(rehashed, existing.password)

    async def component_init(self) -> None:
        password = self.password
        if not password:
            password = secrets.token_urlsafe(9)
            self.config.set_option("password", password)
            source = cast(_WritableConfigSource, self.config.get_source())
            await source.save()

        auth = self.server.lookup_component("authorization")

        salt = secrets.token_bytes(32)
        hashed_pass = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), salt, HASH_ITER
        ).hex()
        existing = auth.users.get(USERNAME)
        if existing is not None:
            if self._password_changed(existing, password):
                jwk_id = existing.jwk_id
                existing.jwt_secret = None
                existing.jwk_id = None
                if jwk_id is not None:
                    auth.public_jwks.pop(jwk_id, None)
            existing.password = hashed_pass
            existing.salt = salt.hex()
        else:
            auth.users[USERNAME] = UserInfo(
                username=USERNAME,
                password=hashed_pass,
                salt=salt.hex(),
                source="moonraker",
            )
        for username in list(auth.users):
            if username in (API_USER, USERNAME):
                continue
            logging.info(f"simple_password_auth: removing user {username}")
            jwk_id = auth.users.pop(username).jwk_id
            if jwk_id is not None:
                auth.public_jwks.pop(jwk_id, None)
        await auth._sync_user_table()

        auth.force_logins = True
        auth.force_login_bypass_trusted = self.local_bypass


def load_component(config: ConfigHelper) -> SimplePasswordAuth:
    return SimplePasswordAuth(config)
