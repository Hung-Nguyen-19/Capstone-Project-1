"""Outbound Telegram Bot API client. Credentials stay in the local .env file."""
from __future__ import annotations
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
VIETNAM = timezone(timedelta(hours=7))


def read_settings(root=ROOT):
    values = {}
    path = Path(root) / '.env'
    config_error = None
    try:
        lines = path.read_text(encoding='utf-8-sig').splitlines() if path.is_file() else []
        for raw in lines:
            if raw.strip() and not raw.lstrip().startswith('#') and '=' in raw:
                key, value = raw.split('=', 1)
                values[key.strip()] = value.strip().strip('\"').strip("'")
    except (OSError, UnicodeError):
        config_error = 'Could not read the local .env file'
    def setting(name, default=''):
        return str(os.environ.get(name, values.get(name, default))).strip()
    return {'enabled': setting('TELEGRAM_ENABLED', 'true').lower() in ('true', '1', 'yes'),
            'token': setting('TELEGRAM_BOT_TOKEN'), 'chat_id': setting('TELEGRAM_CHAT_ID'), 'config_error': config_error}


def redact(value, token=''):
    text = str(value)
    if token:
        text = text.replace(token, '[REDACTED]')
    return re.sub(r'\b\d{6,}:[A-Za-z0-9_-]{20,}\b', '[REDACTED]', text)[:500]


def vietnam_time(value=None):
    try:
        date = datetime.fromisoformat(str(value).replace('Z', '+00:00')) if value else datetime.now(timezone.utc)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone(VIETNAM).strftime('%d/%m/%Y %H:%M:%S') + ' (UTC+7)'
    except (TypeError, ValueError):
        return 'Không có thời gian xác thực'


def notification_text(notice):
    record = notice['record']
    lines = ['TopoNetAI - ' + ('SỰ CỐ VẪN TỒN TẠI' if notice.get('notificationKind') == 'reminder' else 'CẢNH BÁO MỚI'),
             'Mức độ: ' + str(record.get('severity') or 'warning').upper(),
             'Thiết bị: ' + str(record.get('device') or 'Network scope'),
             'Trạng thái: ' + str('SOLVED' if record.get('state') == 'RESOLVED' else record.get('state') or record.get('event_type') or 'FINDING'),
             'Nội dung: ' + str(record.get('message') or record.get('field') or 'Sự cố cần kiểm tra')]
    related = record.get('related_alerts') or []
    if record.get('device_uid'):
        lines.append('Node UID: ' + str(record['device_uid']))
    if record.get('mac_address'):
        lines.append('MAC: ' + str(record['mac_address']))
    if len(related) > 1:
        lines.append('Sự kiện liên quan: ' + str(len(related)))
    if record.get('rule_id'):
        lines.append('Rule: ' + str(record['rule_id']))
    if record.get('field'):
        lines.append('Trường: ' + str(record['field']))
    if record.get('incident_id'):
        lines.append('Incident: ' + str(record['incident_id']))
    lines.append(('Xác nhận vẫn tồn tại: ' if notice.get('notificationKind') == 'reminder' else 'Thời gian phát hiện: ') + vietnam_time(notice.get('timestamp')))
    # Plain text avoids treating device names/messages as Telegram markup.
    return '\n'.join(lines)[:3800]


class TelegramClient:
    def __init__(self, root=ROOT):
        self.root = Path(root)

    def status(self):
        cfg = read_settings(self.root)
        valid = bool(re.fullmatch(r'\d{6,}:[A-Za-z0-9_-]{20,}', cfg['token']) and
                     re.fullmatch(r'-?\d+|@[A-Za-z0-9_]+', cfg['chat_id']))
        return {'enabled': cfg['enabled'], 'token_present': bool(cfg['token']),
                'chat_id_present': bool(cfg['chat_id']), 'configured': valid, 'config_error': cfg['config_error']}

    def send_text(self, text):
        cfg = read_settings(self.root)
        status = self.status()
        if not cfg['enabled'] or not status['configured']:
            return {'ok': False, 'retryable': False, 'error': 'Telegram is disabled or TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID is missing or invalid'}
        request = urllib.request.Request('https://api.telegram.org/bot' + cfg['token'] + '/sendMessage',
            data=json.dumps({'chat_id': cfg['chat_id'], 'text': text, 'link_preview_options': {'is_disabled': True}}).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                payload = json.load(response)
            if not payload.get('ok'):
                return {'ok': False, 'retryable': False, 'error': redact(payload.get('description', 'Telegram rejected the message'), cfg['token'])}
            return {'ok': True, 'message_id': payload.get('result', {}).get('message_id')}
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read())
            except (ValueError, OSError):
                payload = {}
            return {'ok': False, 'http_status': exc.code, 'retryable': exc.code == 429 or exc.code >= 500,
                    'retry_after': min(30, max(1, int(payload.get('parameters', {}).get('retry_after') or 2))),
                    'error': redact(payload.get('description') or f'Telegram HTTP {exc.code}', cfg['token'])}
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            return {'ok': False, 'retryable': True, 'error': redact(type(exc).__name__ + ': ' + str(exc), cfg['token'])}


def main():
    parser = argparse.ArgumentParser(description='Check or test the local Telegram alert connection')
    parser.add_argument('--test', action='store_true', help='Send one connection-test message to the configured chat')
    args = parser.parse_args()
    client = TelegramClient()
    if not args.test:
        print(json.dumps(client.status(), ensure_ascii=False))
        return 0
    result = client.send_text('TopoNetAI - KIỂM TRA KẾT NỐI\nBot đã nhận được tin kiểm tra.\nThời gian: ' + vietnam_time())
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
