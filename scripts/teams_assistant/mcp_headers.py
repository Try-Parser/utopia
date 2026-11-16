"""Claude Code ``headersHelper`` for bot-owned OAuth MCP servers (run as ``python -I mcp_headers.py <settings.json> <server>``).

Prints ``{"Authorization": "Bearer <access token>"}`` for the bot's own sign-in to that server, refreshing the
short-lived access token (15 minutes on some servers) from the DPAPI vault when it is close to expiry. Verified live
(2026-11-04, claude -p): Claude Code runs the helper at connect and again after a 401, then retries the
request, so a run longer than one token lifetime keeps working. The token goes to stdout only: never to
argv, environment, files or logs. Any failure prints ``{}`` and exits 1, so the server shows as failed.
"""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv[0] == '--tool-server':
            # The bot's own credentialed tool server: its per-run loopback token sits in the bot's private folder,
            # which the run itself is denied; only this helper (run by the CLI, outside the hook) reads it.
            token = Path(argv[1]).read_text(encoding='ascii').strip()
            if not token:
                raise ValueError('empty tool-server token')
            sys.stdout.write(json.dumps({'Authorization': 'Bearer ' + token}))
            return 0
        from teams_assistant.connections import ConnectionDoctor, ConnectionSettings
        settings_file, server = Path(argv[0]), argv[1]
        options = json.loads(settings_file.read_text(encoding='utf-8'))
        settings = ConnectionSettings.from_config({'connections': options['connections'], 'reply_behavior': options.get('reply_behavior', {})})
        if server not in settings.oauth_servers:
            raise KeyError(server)
        token = ConnectionDoctor(settings, Path(options['private_dir'])).oauth_connection(server).access_token()
        sys.stdout.write(json.dumps({'Authorization': 'Bearer ' + token}))
        return 0
    except Exception:
        sys.stdout.write('{}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
