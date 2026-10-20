"""Offline reference agents. Detailed results are emitted only to the local runner."""
import ast
import json
import os
from pathlib import Path


def audit(root):
    issues = []
    checks = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in {'.git', 'node_modules', '.venv', 'vendor'} and not Path(current, d).is_symlink()]
        for name in files:
            path = Path(current, name)
            if path.is_symlink() or path.suffix not in {'.py', '.json'}:
                continue
            if checks >= 500:
                return {'checks': checks, 'findings': issues, 'truncated': True}
            if path.stat().st_size > 1_000_000:
                continue
            checks += 1
            try:
                content = path.read_text(encoding='utf-8')
                if path.suffix == '.py':
                    ast.parse(content)
                else:
                    json.loads(content)
            except (SyntaxError, ValueError, UnicodeError) as error:
                issues.append({'file': str(path.relative_to(root)), 'issue': type(error).__name__})
    return {'checks': checks, 'findings': issues, 'truncated': False}


def main():
    operation = os.environ.get('RUNSUB_OPERATION')
    if operation == 'repository_audit':
        result = audit(Path('/workspace'))
    elif operation == 'content_brief':
        data = json.loads(input())
        topic = data['topic']
        result = {'checks': 1, 'findings': [], 'topic': topic,
                  'outline': ['Reader questions', 'Introduction to ' + topic, 'Examples', 'Limitations', 'Next steps'],
                  'notice': 'Template only; no model provider is configured.'}
    else:
        raise SystemExit(2)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
