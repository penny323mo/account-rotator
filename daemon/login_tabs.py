"""Close sign-in pages that agy / Claude Code opened by themselves while they could not read their login.

2026-12-10 22:16-00:30 the Keychain answered about two requests a second; `agy -p` runs of other agents timed out
reading their token ("Keyring LoadStoredToken timed out ... silent auth failed"), started a Google sign-in and left
an Antigravity sign-in page in Safari each time; Claude Code left claude.ai/login pages. The rotator's own sign-ins
never open a browser (no-browser shim) and closed only their own pages, so these piled up.

While the live account of a tool is known (its sign-in works), a sign-in page of that tool's own OAuth client is a
leftover: it is closed. Only pages of these clients are touched; a browser that is not running is not started."""
import subprocess

# The OAuth clients in the pages' URLs (also URL-encoded inside claude.ai/login?returnTo=...)
CLIENTS = {
    'agy': ('client_id=1071006060591', 'https://antigravity.google/oauth-callback'),
    'claude': ('9d1c250a-e61b-44d9-88ed-5944d1962f5e',),
}
BROWSERS = ('Safari', 'Google Chrome')
SCRIPT = """
set n to 0
if application "%(app)s" is running then
    tell application "%(app)s"
        repeat with w in windows
            repeat with i from (count of tabs of w) to 1 by -1
                set u to URL of tab i of w
                if u is not missing value then
                    if %(test)s then
                        close tab i of w
                        set n to n + 1
                    end if
                end if
            end repeat
        end repeat
    end tell
end if
return n
"""


def script(app, kinds):
    marks = [m for k in kinds for m in CLIENTS[k]]
    test = ' or '.join(f'u starts with "{m}"' if m.startswith('https://') else f'u contains "{m}"' for m in marks)
    return SCRIPT % {'app': app, 'test': test}


def close(kinds, run=subprocess.run):
    """Number of leftover sign-in pages closed for these tools ('agy' / 'claude'). Never raises."""
    kinds = [k for k in kinds if k in CLIENTS]
    if not kinds:
        return 0
    closed = 0
    for app in BROWSERS:
        try:
            r = run(['osascript', '-e', script(app, kinds)], capture_output=True, text=True, timeout=30)
            closed += int((r.stdout or '0').strip() or 0) if r.returncode == 0 else 0
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return closed
