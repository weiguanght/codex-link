"""Referenced local downloads, streamed by LinkHandler without a size ceiling."""
import hashlib
from pathlib import Path
import re

from bridge.files import MARKDOWN_PATH
from bridge.model import ordered_turns, items_array
from .file_transfers import FileUploads


def artifact_paths(state, codex_home):
    roots = [Path(codex_home) / 'visualizations']
    if state.get('cwd'):
        roots.append(Path(state['cwd']))
    roots = [root.resolve() for root in roots]
    candidates = set()
    for turn in ordered_turns(state):
        for item in items_array(turn.get('items')):
            if item.get('type') in ('agentMessage', 'assistantMessage'):
                candidates.update(match[1] or match[2] for match in MARKDOWN_PATH.finditer(item.get('text', '')))
            for attachment in item.get('content', []) if isinstance(item.get('content'), list) else []:
                if isinstance(attachment, dict) and attachment.get('type') in ('localImage', 'image', 'file'):
                    value = attachment.get('path', attachment.get('url'))
                    if isinstance(value, str): candidates.add(value)
    result = {}
    for raw in candidates:
        path = Path(re.sub(r':\d+$', '', raw))
        if not path.is_absolute(): continue
        try:
            path = path.resolve(strict=True)
            if not any(root in path.parents for root in roots) or not path.is_file(): continue
        except (OSError, ValueError):
            continue
        key = hashlib.sha256(str(path).encode()).hexdigest()
        result[key] = {'path': path, 'reference': raw, 'name': path.name,
                       'image': path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.gif', '.webp')}
    return result


class LocalArtifacts:
    """Keep the vendor snapshot intact and retain its per-chat/path allowlist."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.host == 'local': self.uploads = FileUploads(self.data_dir)

    def artifact(self, thread_id, artifact_id):
        session = self.session(thread_id, attach=False)
        with session.condition:
            files = artifact_paths(session.state or {}, self.store.home) if self.host == 'local' else {}
        if artifact_id not in files:
            raise KeyError('文件不属于此聊天的工作目录')
        return files[artifact_id]

    def timeline_read(self, thread_id, mode='page', **options):
        result = super().timeline_read(thread_id, mode, **options)
        if self.host != 'local': return result
        session = self.session(thread_id, attach=False)
        with session.condition:
            texts = [session.timeline.details.get(result['key'], '')] if mode == 'detail' else [
                row['text'] for row in result['rows'] if row['role'] == 'assistant']
            state = {'cwd': (session.state or {}).get('cwd'),
                     'turns': [{'items': [{'type': 'agentMessage', 'text': text} for text in texts]}]}
        files = artifact_paths(state, self.store.home)
        result['files'] = [{k: file[k] for k in ('name', 'reference', 'image')} | {'id': identifier}
                           for identifier, file in files.items()]
        return result
