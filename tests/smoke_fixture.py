"""Disposable loopback-only bridge; every Codex operation is synthetic."""
import copy
import struct
import zlib
import hashlib
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid

from test_link import Interfaces, LoopbackV4Server, LinkServer, UPSTREAM, ipaddress
from test_history import SpyBridge, database, log, message, uid, record
from test_settings import FakeRuntime, FakeSchema
from mac.settings import CodexSettings
from mac.file_transfers import FileUploads as Uploads
from bridge.service import LiveSession
from bridge.timeline import group_turn, bounded_process
from mac import workspace_http

directory = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / 'build')
root = Path(directory.name).resolve()
home = root / 'codex'; home.mkdir()
project = root / 'sample-project'; project.mkdir()
(project / 'Sources').mkdir()
(project / 'Sources/example.swift').write_text('let workspaceValue = "baseline"\n')
subprocess.run(['/usr/bin/git', 'init', '-q', str(project)], check=True)
subprocess.run(['/usr/bin/git', '-C', str(project), 'add', '--', 'Sources/example.swift'], check=True)
subprocess.run(['/usr/bin/git', '-C', str(project), '-c', 'user.name=Synthetic', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Synthetic workspace baseline'], check=True)
(project / 'Sources/example.swift').write_text('let workspaceValue = "staged"\n')
subprocess.run(['/usr/bin/git', '-C', str(project), 'add', '--', 'Sources/example.swift'], check=True)
(project / 'Sources/example.swift').write_text('let workspaceValue = "working"\n')
(project / 'README.txt').write_text('Synthetic workspace preview\n')
for relative in ('apps/client', 'apps/tools/worker'):
    folder = project / relative; folder.mkdir(parents=True)
    (folder / 'tracked.txt').write_text('baseline\n')
    subprocess.run(['/usr/bin/git', 'init', '-q', str(folder)], check=True)
    subprocess.run(['/usr/bin/git', '-C', str(folder), 'add', '.'], check=True)
    subprocess.run(['/usr/bin/git', '-C', str(folder), '-c', 'user.name=Synthetic', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Nested baseline'], check=True)
    (folder / 'tracked.txt').write_text('staged\n')
    subprocess.run(['/usr/bin/git', '-C', str(folder), 'add', '.'], check=True)
    (folder / 'tracked.txt').write_text('working nested\n')

artifact_path = project / '新版 IPA.ipa'
artifact_path.write_bytes(b'Synthetic IPA download fixture\n')
large_artifact = project / 'large-download.bin'
with large_artifact.open('wb') as stream:
    stream.write(b'LARGE_DOWNLOAD_START')
    stream.seek(64 * 1024 * 1024)
    stream.write(b'LARGE_DOWNLOAD_END')
artifact_id = hashlib.sha256(str(artifact_path).encode()).hexdigest()
preview_text = project / 'short.txt'
preview_text.write_text('Native preview text fixture\n')
preview_markdown = project / 'longest-conversation-document.md'
preview_markdown.write_text('# 文件预览\n\n| 项目 | 状态 |\n| --- | --- |\n| 文本 | **已完成** |\n')
preview_image = project / 'image.png'
def png_chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
preview_image.write_bytes(b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>IIBBBBB', 2, 2, 8, 2, 0, 0, 0))
    + png_chunk(b'IDAT', zlib.compress(b'\x00\x00\x80\xff\x00\x80\xff' * 2)) + png_chunk(b'IEND', b''))
ARTIFACTS = {hashlib.sha256(str(path).encode()).hexdigest(): path for path in (artifact_path, preview_text, preview_markdown, preview_image, large_artifact)}
ARTIFACT_ROWS = [{'id': key, 'reference': str(path), 'name': path.name, 'image': path.suffix == '.png'} for key, path in ARTIFACTS.items()]

DB = database(home, [{'number': 1, 'cwd': str(project)}, {'number': 2, 'cwd': str(project), 'originator': 'Codex Desktop'}])
log(home, 1, message('user', 'Synthetic smoke fixture') + message('assistant', '这是来自本机日志的只读历史。'), cwd=str(project))
log(home, 2, message('user', '请完善远程会话的原生界面。')
    + record('turn_context', {'model': 'gpt-5.4', 'service_tier': 'default'})
    + record('event_msg', {'type': 'token_count', 'info': {
        'total_token_usage': {'input_tokens': 1000000, 'cached_input_tokens': 400000,
                              'output_tokens': 250000, 'reasoning_output_tokens': 100000, 'total_tokens': 1250000},
        'last_token_usage': {'total_tokens': 24000}, 'model_context_window': 128000}}), cwd=str(project))


TOOL_COMMAND = 'printf "%s\\n" "中文 command with a long argument to verify wrapping and horizontal scrolling on narrow screens"\necho second-command'
TOOL_PATCH = 'apps/client/Sources/example.swift\n@@ -1,2 +1,2 @@\n-let workspaceValue = "before"\n+let workspaceValue = "after"\n let same = 3\n\napps/client/README.md\n@@ -1 +1 @@\n-old docs\n+new docs'
TOOL_DETAILS = {
    't1': 'rg --files ios/CodexLink\n\n\x1b[32mNativeChat.swift\x1b[0m\n' + 'Synthetic tool output\n' * 40 + 'Synthetic output final page',
    't2': TOOL_COMMAND + '\n\nSynthetic second output',
    'f1': TOOL_PATCH,
}


class NativeFixture(SpyBridge):
    def __init__(self, home):
        super().__init__(home)
        self.sequence = 1; self.attempts = {}; self.submissions = {}; self.responses = []; self.uploads = Uploads(root / 'uploads')
        self.accounts = SimpleNamespace(public=lambda: {'accounts': [], 'canSwitch': False}, gate=threading.RLock(), check_ready=lambda: None)
        self.data_dir = root
        self.live = {}
        self.message_actions = {}
        self.connected = True
        self.scroll_started = None
        self.pagination = False
        self.pagination_delay = 0
        self.rendering = False
        self.scroll_stage = 0
        self.model = 'gpt-5.4'
        self.effort = 'high'
        self.last_send_mode = None
        self.rejected_steers = 0
        self.last_creation = None
        self.user_message = '请完善远程会话的原生界面。'
        self.process_reads = 0
        self.process_running = False
        self.interaction_requests = None
        self.interaction_report = []
        self.interaction_resolve_at = None
    def session(self, key, **_):
        self.store.get(key)
        return self.live.setdefault(key, LiveSession(key))
    def message_action(self, key, body):
        identifier = body['id']
        if identifier not in self.message_actions:
            if 'Synthetic rejected edit' in body.get('text', '') and 'Mobile edit confirmed' not in body.get('text', ''):
                raise ValueError('Synthetic edit rejection')
            if body.get('action') == 'edit':
                self.user_message = body['text']; self.sequence += 1
                self.message_actions[identifier] = {'id': key, 'host': 'local', 'status': 'accepted'}
            else:
                project_key = self.hosts.projects()[0]['key']
                self.message_actions[identifier] = dict(self.create_chat(project_key, 'Synthetic branch', identifier), status='created')
        return self.message_actions[identifier]
    def activity(self, _): return []
    def timeline_read(self, key, mode='page', **options):
        if mode == 'page' and not options.get('before'):
            self.pagination = False
            self.pagination_delay = 0
            self.rendering = False
        rows = [dict(key='u1', role='user', kind='userMessage', text=self.user_message, order=0, version=str(len(self.user_message)), truncated=False, editable=True),
                dict(key='t1', role='activity', kind='commandExecution', title='检查项目结构', text='rg --files ios/CodexLink', inputLength=len('rg --files ios/CodexLink'), status='completed', exitCode=0, durationMs=125, order=1, version='v1', truncated=True),
                dict(key='a1', role='assistant', kind='agentMessage', text='已经梳理了项目、会话与输入区的交互。\n\n## 本次调整\n- 公式：$x^2$\n- 原生消息流与执行状态\n- 输入区和审批操作\n\n```swift\nlet client = NativeAPI()\n```\n\n```diff\n--- a/example.swift\n+++ b/example.swift\n@@ -1 +1 @@\n-oldValue\n+newValueWithAnIntentionallyLongLineForNativeDiffWrappingInTheIOSConversation\n```', order=2, version='v1', truncated=False, forkable=True)]
        rows[2]['text'] += f'\n\n[新版 IPA](<{artifact_path}>)'
        rows[2]['text'] += '\n\n| 文件 | 状态 |\n| :--- | ---: |\n| **Native table** | rendered |\n'
        rows[2]['text'] += f'\n[文本预览](<{preview_text}>) · [图片预览](<{preview_image}>)'

        rows[2:2] = [
            dict(key='t2', role='activity', kind='commandExecution', title='执行命令', text=TOOL_COMMAND, inputLength=len(TOOL_COMMAND), status='failed', exitCode=17, order=1, version='v1', truncated=True),
            dict(key='f1', role='activity', kind='fileChange', title='文件变更', text=TOOL_PATCH[:80], inputLength=len(TOOL_PATCH), status='completed', order=1, version='v1', truncated=True),
        ]
        if self.scroll_started is not None:
            stage = sum(time.monotonic() - self.scroll_started >= seconds for seconds in (18, 22))
            if stage != self.scroll_stage:
                self.scroll_stage = stage
                self.sequence += 1
            rows = [dict(key=f'history-{i}', role='user', kind='userMessage',
                         text=f'History entry {i:02d}: ' + 'Earlier discussion for reading and reviewing. ' * 5,
                         order=i - 24, version='v1', truncated=False) for i in range(24)] + rows
            rows.append(dict(key='scroll-baseline', role='assistant', kind='agentMessage', text='History reading baseline', order=3, version='v1', truncated=False))
            if stage:
                rows.append(dict(key='scroll-background', role='assistant', kind='agentMessage',
                                 text='Synthetic background update' if stage == 1 else 'Synthetic background update complete',
                                 order=4, version=f'v{stage}', truncated=False))
        if self.interaction_resolve_at is not None and time.monotonic() >= self.interaction_resolve_at:
            self.interaction_requests = []
            self.interaction_resolve_at = None
            self.interaction_report.append('Mac 已处理此请求')
            self.sequence += 1
        if self.interaction_requests is not None and self.interaction_report:
            rows.append(dict(key='mobile-response-report', role='assistant', kind='agentMessage',
                             text='\n\n'.join(self.interaction_report), order=5, version=str(self.sequence), truncated=False))
        meta = {'id': key, 'title': '优化 Codex Remote 交互', 'cwd': str(project), 'host': 'local', 'model': self.model, 'effort': self.effort, 'provider': 'synthetic', 'connected': self.connected, 'status': 'idle', 'historyComplete': True,
                'requests': [{'id': 'request-1', 'supported': True, 'method': 'item/commandExecution/requestApproval', 'params': {'command': 'echo synthetic-only', 'reason': '测试原生审批组件'}}], 'submissions': []}
        if self.interaction_requests is not None:
            meta['requests'] = copy.deepcopy(self.interaction_requests)
        if mode == 'detail':
            row_key = options['cursor'].split('.')[-1]
            text = TOOL_DETAILS[row_key]
            offset = options.get('offset', 0)
            end = min(len(text), offset + 256)
            return {'key': row_key, 'version': 'v1', 'text': text[offset:end], 'offset': offset, 'next': end if end < len(text) else None}
        if self.pagination:
            cursor = options.get('before') if mode == 'page' else options.get('start')
            start = int(cursor.split('page-')[-1]) if cursor and 'page-' in cursor else 12
            if mode == 'page' and cursor and 'page-' in cursor:
                if self.pagination_delay:
                    print(f'History page requested at {time.time():.3f}: {cursor}', flush=True)
                time.sleep(self.pagination_delay)
                start = max(0, start - 6)
                if self.pagination_delay:
                    print(f'History page returned at {time.time():.3f}: page-{start}', flush=True)
            last = start + 6 if mode == 'page' and cursor and 'page-' in cursor else (24 if self.pagination_delay else 36)
            history = [dict(key=f'page-{i}', role='user', kind='userMessage',
                            text=f'Auto history {i:02d}: ' + 'Earlier message for automatic pagination. ' * 4,
                            order=i - 30, version='v1', truncated=False) for i in range(start, last)]
            initial_reset = mode == 'changes' and not (cursor and 'page-' in cursor)
            return {'epoch': 'synthetic', 'sequence': self.sequence, 'rows': history if mode == 'page' or options.get('after') != self.sequence else [],
                    'reset': initial_reset, 'before': f'synthetic.page-{start}', 'hasMore': start > 0, 'meta': meta}
        if self.rendering:
            rendered = []
            for i in range(80):
                text = f'Render message {i:02d}: ' + 'Read, scroll and select this unchanged message. ' * 4
                if i % 2:
                    text += '\n\n## Markdown\n- **Stable text** and `inline code`\n- [Documentation](https://example.com)\n\n| Item | Result |\n| --- | --- |\n| Rendering | Ready |'
                rendered.append(dict(key=f'render-{i}', role='assistant' if i % 2 else 'user', kind='agentMessage' if i % 2 else 'userMessage',
                                     text=text, order=i, version='v1', truncated=False))
            return {'epoch': 'synthetic', 'sequence': self.sequence, 'rows': rendered if mode == 'page' or options.get('after') != self.sequence else [],
                    'reset': mode == 'changes' and options.get('after') != self.sequence, 'before': 'synthetic.render-0', 'hasMore': False, 'meta': meta}
        if options.get('grouped') or mode == 'process':
            for index, row in enumerate(rows):
                row.update(turnId='synthetic-turn', turnStatus='inProgress' if self.process_running else 'completed', order=index)
            if self.process_running:
                rows = [row for row in rows if row['key'] != 'a1']
                rows += [dict(key='process-progress', role='assistant', kind='agentMessage', phase='commentary',
                              text='Synthetic process commentary', order=6, version='v1', turnId='synthetic-turn'),
                         dict(key='process-steer', role='user', kind='steeringUserMessage', text='Synthetic additional input',
                              order=7, version='v1', turnId='synthetic-turn')]
                meta['status'] = 'active'
            projected, process, summary = group_turn(rows, dict(id='synthetic-turn', status='inProgress' if self.process_running else 'completed',
                                                              startedAt=int(time.time() * 1000) - 65000, durationMs=65000))
            if mode == 'process':
                self.process_reads += 1
                if options.get('turnId') != 'synthetic-turn': raise ValueError('Unknown synthetic turn')
                selected, next_offset = bounded_process(process, options.get('offset', 0), options.get('limit', 40))
                return dict(epoch='synthetic', turnId='synthetic-turn', summaryVersion=summary['version'], rows=selected,
                            next=next_offset, hasMore=next_offset is not None, files=ARTIFACT_ROWS)
            rows = projected
        return {'epoch': 'synthetic', 'sequence': self.sequence, 'rows': rows if mode == 'page' or options.get('after') != self.sequence else [], 'before': 'synthetic.u1', 'hasMore': False, 'meta': meta, 'files': ARTIFACT_ROWS}
    def send(self, thread, text, identifier, mode="send", *_, **__):
        self.last_send_mode = mode
        if text.startswith('Synthetic mobile '):
            self.interaction_resolve_at = None
            self.interaction_report = []
            if text == 'Synthetic mobile inputs':
                self.interaction_requests = [
                    {'id': 'mobile-command', 'supported': True, 'method': 'item/commandExecution/requestApproval',
                     'params': {'command': 'echo mobile-only', 'cwd': str(project), 'reason': '原生移动审批测试'}},
                    {'id': 'mobile-input', 'supported': True, 'method': 'item/tool/requestUserInput',
                     'params': {'questions': [
                         {'id': 'choice', 'header': '选择', 'question': '选择本次处理方式', 'options': [
                             {'label': 'A', 'description': '第一个选项'}, {'label': 'B', 'description': '第二个选项'}]},
                         {'id': 'notes', 'header': '说明', 'question': '填写补充说明', 'options': None},
                     ]}},
                ]
            elif text == 'Synthetic mobile approvals':
                self.interaction_requests = [
                    {'id': 'mobile-permission', 'supported': True, 'method': 'item/permissions/requestApproval',
                     'params': {'reason': '仅本轮权限', 'permissions': {'network': {'enabled': True}}}},
                    {'id': 'mobile-decline', 'supported': True, 'method': 'item/commandExecution/requestApproval',
                     'params': {'command': 'echo decline-only', 'availableDecisions': ['decline']}},
                    {'id': 'mobile-cancel', 'supported': True, 'method': 'item/fileChange/requestApproval',
                     'params': {'reason': '取消文件审批', 'availableDecisions': ['cancel'],
                                'changes': [{'path': 'example.swift', 'diff': '-old\n+new'}]}},
                ]
            elif text == 'Synthetic mobile desktop':
                self.interaction_requests = [{'id': 'mobile-desktop', 'supported': True, 'method': 'item/commandExecution/requestApproval',
                                              'params': {'command': 'echo desktop-resolution', 'reason': '等待 Mac 处理'}}]
                self.interaction_resolve_at = time.monotonic() + 10
            elif text == 'Synthetic mobile reset':
                self.interaction_requests = None
        if text == 'Synthetic process running': self.process_running = True
        if text == 'Synthetic process completed': self.process_running = False
        if text == 'Synthetic finished steer race' and mode == 'steer':
            self.rejected_steers += 1
            raise ValueError('当前任务已经结束，请使用普通发送')
        if text.startswith('Synthetic long user message'):
            self.user_message = text
        if text in ('Synthetic pagination regression', 'Synthetic pagination anchor regression'):
            self.pagination = True
            self.rendering = False
            self.pagination_delay = 5 if text == 'Synthetic pagination anchor regression' else 0
            self.scroll_started = None
        if text == 'Synthetic scroll regression':
            self.pagination = False
            self.rendering = False
            self.scroll_started = time.monotonic()
            self.scroll_stage = 0
        if text == 'Synthetic rendering regression':
            self.pagination = False
            self.scroll_started = None
            self.rendering = True
        self.attempts[identifier] = self.attempts.get(identifier, 0) + 1
        self.submissions.setdefault(identifier, text)
        if text in ('Synthetic retry', 'Synthetic pending steer') and self.attempts[identifier] == 1: return {'status': 'unknown', 'confirmed': False}
        self.sequence += 1
        return {'status': 'accepted', 'confirmed': True}
    def interrupt(self, key): self.sequence += 1; return {'ok': True}
    def respond(self, key, request, response):
        self.responses.append((key, request, response))
        if self.interaction_requests is not None:
            print('Mobile fixture response:', request, 'answers' if 'answers' in response else response.get('decision'), flush=True)
            if not any(row['id'] == request for row in self.interaction_requests):
                raise ValueError('此请求已处理或已过期')
            self.interaction_requests = [row for row in self.interaction_requests if row['id'] != request]
            if 'answers' in response:
                for question, answers in response['answers'].items():
                    self.interaction_report.append('Mobile ' + question + ': ' + answers[0])
            else:
                self.interaction_report.append(request + ': ' + response['decision'])
            self.sequence += 1
        return {'ok': True, 'status': 'submitted'}
    def catalog(self, key, refresh=False):
        return {'models': [{'id': 'gpt-5.4', 'name': 'GPT-5.4', 'efforts': ['low', 'medium', 'high'], 'defaultEffort': 'medium'}, {'id': 'synthetic-restricted', 'name': 'Synthetic Restricted', 'efforts': ['minimal', 'high'], 'defaultEffort': 'high'}], 'skills': [], 'sendCount': len(self.submissions), 'lastAttemptCount': list(self.attempts.values())[-1] if self.attempts else 0, 'lastSendMode': self.last_send_mode, 'rejectedSteers': self.rejected_steers, 'lastCreation': self.last_creation, 'processReads': self.process_reads}
    def upload(self, key, identifier, name, data): return self.uploads.put(key, identifier, name, data)
    def settings(self, key, model, effort, **kwargs):
        self.model, self.effort = model, effort
        self.sequence += 1
        return {'ok': True}
    def artifact(self, key, identifier):
        path = ARTIFACTS.get(identifier)
        if path is None: raise KeyError('Unknown synthetic artifact')
        return {'path': path, 'name': path.name, 'image': path.suffix == '.png'}
    def rename(self, key, title):
        with sqlite3.connect(DB) as conn: conn.execute('UPDATE threads SET title=? WHERE id=?', (title, key))
        for server in servers: server.reading.catalog.expires = 0
        return {'ok': True}
    def create_chat(self, project_key, title, request, settings=None):
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, request))
        folder = self.hosts.workspace.project(project_key)['cwd'] if project_key else str(project)
        self.last_creation = {'project': project_key, 'title': title, 'settings': settings or {}}
        with sqlite3.connect(DB) as conn:
            conn.execute('INSERT OR IGNORE INTO threads(id,title,cwd,originator,source,updated_at,archived) VALUES (?,?,?,?,?,?,?)', (key,title,folder,'Codex Desktop','vscode',1900000000,0))
        for server in servers: server.reading.catalog.expires = 0
        return {'id': key, 'host': 'local', 'message': 'Synthetic conversation created'}


def synthetic_archive(bridge, key, archived):
    bridge.store.get(key)
    with sqlite3.connect(DB) as connection:
        connection.execute('UPDATE threads SET archived=? WHERE id=?', (int(archived), key))
    return {'ok': True}


workspace_http.archive = synthetic_archive
bridge = NativeFixture(home)
net = Interfaces(('127.0.0.1',), (), (ipaddress.ip_network('127.0.0.0/8'),))
v4 = LoopbackV4Server(('127.0.0.1', 0), bridge, UPSTREAM / 'web', root, net, confirm=lambda *_: True)
v6 = LinkServer(('::1', v4.server_port), bridge, UPSTREAM / 'web', root, net)
servers = (v4, v6)
v6.auth, v6.devices = v4.auth, v4.devices
v4.workspace.create({'id': uid(900), 'name': 'codex-link', 'cwd': str(project)})
runtime = FakeRuntime(home)
v4.codex_settings = CodexSettings(bridge, v4.workspace, rpc_factory=lambda: runtime, schema=FakeSchema())
v6.codex_settings = v4.codex_settings
for server in servers: threading.Thread(target=server.serve_forever, daemon=True).start()
Path(sys.argv[1]).write_text(json.dumps({'port': v4.server_port, 'pin': v4.pin, 'id': v4.identity['id'], 'project': str(project)}))
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
signal.signal(signal.SIGINT, lambda *_: stop.set())
try: stop.wait()
finally:
    for server in servers: server.shutdown(); server.server_close()
    directory.cleanup()
