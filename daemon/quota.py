"""Account-scoped quota reads. Credentials stay in Keychain / process memory.

Protocol reference: ibravemonkey/agyp, d9141ca3390ab815bebb9c9845d2409009cfff7d,
pkg/profile/quota.go. No source code or OAuth credential literals are vendored.
"""
import base64
import hashlib
import json
import math
import re
import subprocess
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from agy_model import listed_models

CLIENT_ID_HASH = 'bf00c418024ba6bf606ccdc37120976e41bc429dd1d46ecf16a729aa532626ea'
CLIENT_SECRET_HASH = '1d2f041093fd95aa8995a038c711d50a7960da09a505381c09a745d6ad0ecc60'  # gitleaks:allow (a SHA-256 used to recognise the secret, not the secret)
BASE = 'https://daily-cloudcode-pa.googleapis.com/v1internal:'
# Since 2026-10-16 the quota summary has the Gemini group only for agy's own client string ("antigravity/cli/<version>";
# any version works); a bare "antigravity" gets the Claude and GPT group alone.
USER_AGENT = 'antigravity/cli/1.3.6'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
# Warm-up model per quota-group model (agy's own ids, lowest effort); Hydrogen is offered on every account so far.
WARM_MODELS = (('Gemini 4 Hydrogen', 'gemini-4-hydrogen-low'), ('Gemini 3.8 Flash', 'gemini-3.8-flash-low'))


class QuotaError(Exception):
    """Only constant, non-sensitive error codes may cross the API boundary."""


def stamp():
    return datetime.now(timezone.utc).isoformat()


def timestamp(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, AttributeError, TypeError):
        return 0


def keychain(service, account):
    try:
        r = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', service,
                            '-a', account, '-w'], capture_output=True, timeout=10)
        if r.returncode:
            raise QuotaError('KEYCHAIN_UNAVAILABLE')
        return r.stdout.rstrip(b'\n')
    except subprocess.TimeoutExpired:
        raise QuotaError('KEYCHAIN_TIMEOUT') from None


def credential(raw):
    try:
        if raw.startswith(b'go-keyring-base64:'):
            raw = base64.b64decode(raw.split(b':', 1)[1], validate=True)
        elif raw.startswith(b'go-keyring-encoded:'):
            raw = bytes.fromhex(raw.split(b':', 1)[1].decode())
        d = json.loads(raw)
        if not isinstance(d.get('token'), dict):
            raise ValueError()
        if not d.get('id_token'):
            # Signed in with agy 1.4.6+, which keeps no id_token; the helper recorded Google's sub at sign-in.
            sub = d['account_sub']
            return d['token'], None, hashlib.sha256(f'https://accounts.google.com|{sub}'.encode()).hexdigest()[:12]
        payload = d['id_token'].split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        ident = hashlib.sha256(f"{claims['iss']}|{claims['sub']}".encode()).hexdigest()[:12]
        return d['token'], claims['aud'], ident
    except Exception:
        raise QuotaError('MALFORMED_CREDENTIAL') from None


def refresh_token(raw):
    try:
        if raw.startswith(b'go-keyring-base64:'):
            raw = base64.b64decode(raw.split(b':', 1)[1], validate=True)
        elif raw.startswith(b'go-keyring-encoded:'):
            raw = bytes.fromhex(raw.split(b':', 1)[1].decode())
        value = json.loads(raw)['token']['refresh_token']
        return value if isinstance(value, str) and value else None
    except Exception:
        return None


class Profiles:
    def __init__(self, metadata=None):
        self.metadata = metadata or Path.home() / '.agy-account/profiles.json'

    def list(self):
        try:
            rows = json.loads(self.metadata.read_text())['profiles']
            if not isinstance(rows, dict) or any(
                not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', k) or
                not isinstance(v, dict) or not re.fullmatch(r'[a-f0-9]{12}', v.get('id', ''))
                for k, v in rows.items()
            ):
                raise ValueError()
            return rows
        except Exception:
            raise QuotaError('PROFILE_METADATA_UNAVAILABLE') from None

    def display_email(self, label):
        # Display-only claim from the already enrolled credential, identity checked.
        try:
            raw = keychain('agy-account-broker', label)
            if credential(raw)[2] != self.list()[label]['id']:
                return None
            if raw.startswith(b'go-keyring-base64:'):
                raw = base64.b64decode(raw.split(b':', 1)[1], validate=True)
            elif raw.startswith(b'go-keyring-encoded:'):
                raw = bytes.fromhex(raw.split(b':', 1)[1].decode())
            d = json.loads(raw)
            if d.get('id_token'):
                payload = d['id_token'].split('.')[1]
                email = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4))).get('email')
            else:
                email = d.get('id_token_email')
            return email if isinstance(email, str) and re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email) and len(email) <= 254 else None
        except Exception:
            return None

    def active(self):
        try:
            live = keychain('gemini', 'antigravity')
            try:
                _, _, ident = credential(live)
                return next((k for k, v in self.list().items() if v['id'] == ident), None)
            except QuotaError:
                pass
            # agy 1.4.6 rewrites the live item without the id_token on each refresh (seen 2026-10-23): it is the
            # enrolled account whose stored copy holds the same refresh token.
            refresh = refresh_token(live)
            for label in self.list():
                try:
                    token, _, _ = self.read(label)
                except QuotaError:
                    continue
                if refresh and token.get('refresh_token') == refresh:
                    return label
            return None
        except QuotaError:
            return None

    def read(self, label):
        rows = self.list()
        if label not in rows:
            raise QuotaError('UNKNOWN_PROFILE')
        token, audience, ident = credential(keychain('agy-account-broker', label))
        if rows[label]['id'] != ident:
            raise QuotaError('PROFILE_IDENTITY_MISMATCH')
        return token, audience, ident


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward Authorization or refresh credentials to a redirected host.
        return None


def request(url, data, access=None, timeout=15):
    if url not in (TOKEN_URL, BASE + 'loadCodeAssist', BASE + 'retrieveUserQuotaSummary', BASE + 'generateContent'):
        raise QuotaError('ENDPOINT_NOT_ALLOWED')
    form = url == TOKEN_URL
    body = urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode()
    headers = {'Content-Type': 'application/x-www-form-urlencoded' if form else 'application/json',
               'User-Agent': USER_AGENT}
    if access:
        headers['Authorization'] = 'Bearer ' + access
    try:
        # Direct TLS to Google; no environment proxy gets account credentials.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(urllib.request.Request(url, body, headers), timeout=timeout) as r:
            raw = r.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise QuotaError('RESPONSE_TOO_LARGE')
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise QuotaError('INVALID_RESPONSE')
            return result
    except urllib.error.HTTPError as e:
        url = None if form or e.code != 403 else verify_url(e)
        if url:  # Google wants the account verified in a browser first (GEMINI_F, 2026-11-16 20:00 on)
            error = QuotaError('VERIFY_REQUIRED')
            error.url = url
            raise error from None
        # Do not include the request, headers, response body, or exception text.
        raise QuotaError(('TOKEN_' if form else 'QUOTA_') + f'HTTP_{e.code}') from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise QuotaError('NETWORK_UNAVAILABLE') from None
    except (ValueError, UnicodeError):
        raise QuotaError('INVALID_RESPONSE') from None


def verify_url(error):
    """The accounts.google.com link of a 403 VALIDATION_REQUIRED ("Verify your account to continue."), else None."""
    try:
        details = json.loads(error.read(64 * 1024)).get('error', {}).get('details') or []
    except (OSError, ValueError, AttributeError):
        return None
    for d in details:
        if isinstance(d, dict) and d.get('reason') == 'VALIDATION_REQUIRED':
            url = (d.get('metadata') or {}).get('validation_url')
            if isinstance(url, str) and url.startswith('https://accounts.google.com/'):
                return url
    return None


def normalize(data):
    """Missing fractions are unknown, never implicit zero or 100 percent."""
    result = []
    groups = data.get('groups')
    if not isinstance(groups, list):
        raise QuotaError('UNSUPPORTED_QUOTA_SCHEMA')
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get('displayName', ''))
        # Gemini 4 Argon has its own group (since 2026-10-23, accounts it was rolled out to); kept apart from Gemini
        family = 'argon' if 'argon' in name.lower() else 'gemini' if 'gemini' in name.lower() else (
            'claude_gpt' if any(x in name.lower() for x in ('claude', 'gpt')) else None)
        if not family:
            continue
        buckets = group.get('buckets', [])
        if not isinstance(buckets, list):
            raise QuotaError('UNSUPPORTED_QUOTA_SCHEMA')
        windows = {}
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            window = bucket.get('window')
            if window not in ('5h', 'weekly'):
                continue
            if window in windows:
                raise QuotaError('AMBIGUOUS_QUOTA_SCHEMA')
            fraction = bucket.get('remainingFraction')
            valid = (type(fraction) in (int, float) and math.isfinite(fraction)
                     and 0 <= fraction <= 1)
            reset = bucket.get('resetTime')
            windows[window] = {
                'remaining_percent': fraction * 100 if valid else None,
                'reset_at': reset if timestamp(reset) else None,
            }
        if any(g['family'] == family for g in result):
            raise QuotaError('AMBIGUOUS_QUOTA_SCHEMA')
        result.append({'family': family, 'windows': windows, 'models': listed_models(group.get('description'))})
    if not result or not any(b['remaining_percent'] is not None
                             for g in result for b in g['windows'].values()):
        raise QuotaError('QUOTA_UNAVAILABLE')
    return result


class QuotaClient:
    def __init__(self, profiles=None, binary=Path(shutil.which('agy') or '/opt/homebrew/bin/agy')):
        self.profiles = profiles or Profiles()
        self.binary = binary
        self.tokens = {}
        self.client_secret = None

    def oauth_client(self, audience):
        # Installed/native OAuth clients are distributed with their registration
        # metadata. Select only the version verified against the pinned source.
        # A changed CLI fails closed; no guesses, remote code, or vendored secret.
        if audience is None:
            # A credential without id_token (agy 1.4.6+) names no client: take the pinned one from the agy binary.
            try:
                binary = self.binary.read_bytes()
            except OSError:
                raise QuotaError('AGY_BINARY_UNAVAILABLE') from None
            ids = {v for v in re.findall(rb'[0-9]{6,20}-[a-z0-9]{32}\.apps\.googleusercontent\.com', binary)
                   if hashlib.sha256(v).hexdigest() == CLIENT_ID_HASH}
            audience = ids.pop().decode() if len(ids) == 1 else None
        if not isinstance(audience, str) or hashlib.sha256(audience.encode()).hexdigest() != CLIENT_ID_HASH:
            raise QuotaError('OAUTH_CLIENT_UNSUPPORTED')
        if self.client_secret is None:
            try:
                binary = self.binary.read_bytes()
            except OSError:
                raise QuotaError('AGY_BINARY_UNAVAILABLE') from None
            found = {v for v in re.findall(rb'GOCSPX-[A-Za-z0-9_-]{28}', binary)
                     if hashlib.sha256(v).hexdigest() == CLIENT_SECRET_HASH}
            if len(found) != 1 or audience.encode() not in binary:
                raise QuotaError('OAUTH_CLIENT_UNSUPPORTED')
            self.client_secret = found.pop().decode()
        return audience, self.client_secret

    def access_token(self, token, audience, ident, force=False):
        refresh = token.get('refresh_token')
        fingerprint = hashlib.sha256((refresh or '').encode()).hexdigest()
        cached = self.tokens.get(ident)
        if not force:
            if cached and cached[0] == fingerprint and cached[2] > time.time() + 120:
                return cached[1]
            if token.get('access_token') and timestamp(token.get('expiry')) > time.time() + 120:
                return token['access_token']
        if not refresh:
            raise QuotaError('LOGIN_REQUIRED')
        client_id, secret = self.oauth_client(audience)
        d = request(TOKEN_URL, {'client_id': client_id, 'client_secret': secret,
                               'grant_type': 'refresh_token', 'refresh_token': refresh})
        if not isinstance(d.get('access_token'), str) or not d['access_token']:
            raise QuotaError('INVALID_TOKEN_RESPONSE')
        # Google refresh tokens normally do not rotate on this grant. If they do,
        # do not overwrite the shared live item or silently claim persistence.
        if d.get('refresh_token') and d['refresh_token'] != refresh:
            raise QuotaError('REFRESH_TOKEN_ROTATED_RELOGIN_REQUIRED')
        lifetime = d.get('expires_in', 0)
        if type(lifetime) not in (int, float) or not 0 < lifetime <= 86400:
            raise QuotaError('INVALID_TOKEN_RESPONSE')
        self.tokens[ident] = (fingerprint, d['access_token'], time.time() + lifetime)
        return d['access_token']

    def signed_in(self, label, call):
        """call(access, project) as the stored account `label`; a stale access token is refreshed once."""
        token, audience, ident = self.profiles.read(label)
        for attempt in range(2):
            access = self.access_token(token, audience, ident, force=bool(attempt))
            try:
                project = request(BASE + 'loadCodeAssist',
                                  {'metadata': {'ideType': 'ANTIGRAVITY'}}, access).get('cloudaicompanionProject')
                if isinstance(project, dict):
                    project = project.get('id')
                if not isinstance(project, str) or not project:
                    raise QuotaError('PROJECT_UNAVAILABLE')
                return call(access, project)
            except QuotaError as e:
                if str(e) != 'QUOTA_HTTP_401' or attempt:
                    raise
        raise QuotaError('LOGIN_REQUIRED')

    def fetch(self, label):
        def summary(access, project):
            groups = normalize(request(BASE + 'retrieveUserQuotaSummary', {'project': project}, access))
            return {'label': label, 'status': 'OK', 'updated_at': stamp(), 'groups': groups,
                    'email': self.profiles.display_email(label) if hasattr(self.profiles, 'display_email') else None}
        return self.signed_in(label, summary)

    def warm(self, label, models=()):
        """Start an idle account's quota clock with one tiny request in its own name, straight to Google: no agy run
        and no Keychain swap, so it works while agy sessions are open (2026-12-01: an agy left open since the day
        before made every helper warm-up answer BUSY for ~20 h and no Gemini account was warmed)."""
        model = next((m for name, m in WARM_MODELS if name in models), WARM_MODELS[0][1])

        def prompt(access, project):
            request(BASE + 'generateContent', {'model': model, 'project': project, 'request': {
                'contents': [{'role': 'user', 'parts': [{'text': 'Reply with OK.'}]}],
                'generationConfig': {'maxOutputTokens': 16}}}, access, timeout=60)
            return {'status': 'PASS', 'warmed': label, 'model': model}
        try:
            return self.signed_in(label, prompt)
        except QuotaError as e:
            raise QuotaError('WARM_' + str(e).replace('QUOTA_', '', 1)) from None


if __name__ == '__main__':
    client = QuotaClient()
    for label in client.profiles.list():
        try:
            print(json.dumps(client.fetch(label)))
        except QuotaError as error:
            print(json.dumps({'label': label, 'status': 'UNAVAILABLE', 'error': str(error)}))
