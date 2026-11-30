"""从 Mooncakes 安装历史版与稳定版；独立项目仅使用已安装的公开 API。"""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import urllib.request
import subprocess
import uuid

from acceptance_common import ROOT, provenance, run, write_json

SCENARIOS = ['device-events', 'batch-audit', 'data-inspector']


def github_release(version):
    request = urllib.request.Request(f'https://api.github.com/repos/prowk/mooncql/releases/tags/v{version}',
                                     headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'mooncql-package-acceptance'})
    with urllib.request.urlopen(request, timeout=30) as response:
        release = json.load(response)
    assert release['tag_name'] == f'v{version}'
    assert not release['draft'] and not release['prerelease'] and release['published_at']
    return {key: release[key] for key in ['tag_name', 'html_url', 'published_at', 'draft', 'prerelease']}


def normalized(data):
    return data.replace(b'\r\n', b'\n')


def check_package(project, contract, folder):
    package = project / '.mooncakes/prowk/mooncql'
    assert package.is_dir()
    manifest = (package / 'moon.mod').read_text(encoding='utf-8')
    assert 'name = "prowk/mooncql"' in manifest
    assert f'version = "{contract["version"]}"' in manifest
    assert 'license = "Apache-2.0"' in manifest
    assert 'repository = "https://github.com/prowk/mooncql"' in manifest
    tag = 'v' + contract['version']
    commit = run(['git', 'rev-parse', tag + '^{}'], folder, 'tag')
    assert commit == contract['commit'], (tag, commit)
    files = ['LICENSE', 'moon.mod', *[name + '/pkg.generated.mbti' for name in contract['packages']]]
    digests = {}
    for index, name in enumerate(files):
        tagged = run(['git', 'show', f'{tag}:{name}'], folder, f'tag-file-{index}')
        installed = (package / name).read_text(encoding='utf-8')
        assert installed.replace('\r\n', '\n').strip() == tagged.replace('\r\n', '\n').strip(), (tag, name)
        digests[name] = hashlib.sha256(normalized((package / name).read_bytes())).hexdigest()
    # 同时核对运行时源码，避免只比接口而漏掉标签与实际发布内容的偏差。
    runtime = {}
    import subprocess
    for path in sorted(package.rglob('*')):
        if not path.is_file() or path.suffix not in ['.mbt', '.c']:
            continue
        name = path.relative_to(package).as_posix()
        tagged = subprocess.run(['git', 'show', f'{tag}:{name}'], cwd=ROOT, capture_output=True, check=True).stdout
        assert normalized(tagged) == normalized(path.read_bytes()), (tag, name)
        runtime[name] = hashlib.sha256(normalized(path.read_bytes())).hexdigest()
    assert len(runtime) > 20
    return {'commit': commit, 'license': 'Apache-2.0', 'public_api_sha256': digests,
            'runtime_files_checked': len(runtime), 'runtime_sha256': runtime}


def accept_version(folder, contract, execute, *, legacy=False):
    folder.mkdir(parents=True)
    project = folder / 'consumer'
    project.mkdir()
    version = contract['version']
    async_version = '0.22.3' if legacy else '0.22.10'
    (project / 'moon.mod').write_text(
        f'name = "acceptance/consumer"\nversion = "0.0.0"\npreferred_target = "native"\n'
        f'import {{ "prowk/mooncql@{version}", "moonbitlang/async@{async_version}", }}\n', encoding='utf-8')
    (project / 'moon.pkg').write_text('', encoding='utf-8')
    sources = [(scenario, ROOT / 'examples' / scenario) for scenario in SCENARIOS]
    if contract['profile'] == 'stable':
        # README 使用稳定版 Session；不把该接口片段混进 0.1 的历史消费项目。
        sources.append(('readme', ROOT / 'cmd/readme'))
    for scenario, source_directory in sources:
        target = project / scenario
        target.mkdir()
        for name in ['main.mbt', 'moon.pkg']:
            source = (source_directory / name).read_text(encoding='utf-8')
            assert '../' not in source and 'internal/' not in source
            if legacy and name == 'moon.pkg' and '"moonbitlang/async"' not in source:
                # 历史工具链要求为异步入口显式导入根包，RC1 会将这项导入判为未使用。
                source = source.replace('import {', 'import {\n  "moonbitlang/async",', 1)
            (target / name).write_text(source, encoding='utf-8')
    report = {'version': version, 'profile': contract['profile'], 'passed': False, 'examples_executed': False,
              'readme_compiled': False}
    try:
        # 没有本地 path 依赖，没有符号链接，运行目录是独立模块。
        run(['moon', 'update'], folder, 'update', cwd=project)
        run(['moon', 'check', '--target', 'native', '--deny-warn'], folder, 'check', cwd=project)
        report['package'] = check_package(project, contract, folder)
        report['github_release'] = github_release(version)
        run(['moon', 'build', '--target', 'native', '--deny-warn'], folder, 'build', cwd=project)
        report['readme_compiled'] = contract['profile'] == 'stable'
        if execute:
            environment = dict(os.environ, CQL_EXAMPLE_ROWS='64', CQL_EXAMPLE_ERROR='1')
            environment.pop('CQL_INSPECT_EXISTING', None)
            for scenario in SCENARIOS:
                output = run(['moon', 'run', scenario], folder, scenario, cwd=project, env=environment)
                assert f'PASS scenario={scenario}' in output
                assert 'PASS expected_error=' in output
            environment['CQL_INSPECT_EXISTING'] = '1'
            output = run(['moon', 'run', 'data-inspector'], folder, 'data-inspector-existing', cwd=project, env=environment)
            assert 'existing=true' in output
            report['examples_executed'] = True
        report['passed'] = True
    finally:
        write_json(folder / 'result.json', report)
    print(f'PASS registry {version}: API, license, tag, runtime sources, build; examples={execute}', flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true', help='在专用 Cassandra 上运行三个场景及错误分支')
    parser.add_argument('--legacy', action='store_true', help='使用历史工具链验证明确标记的不可变历史包')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--candidate-version', help='发布后显式验收刚发布、尚未登记到历史合同的版本')
    parser.add_argument('--candidate-commit', help='候选标签必须指向这个完整提交')
    args = parser.parse_args()
    assert not (args.legacy and (args.candidate_version or args.candidate_commit)), 'candidate validation requires the RC toolchain profile'
    output = (args.output or ROOT / '.artifacts' / f'package-acceptance-{uuid.uuid4().hex}').resolve()
    output.mkdir(parents=True, exist_ok=False)
    contracts = json.loads((ROOT / 'fixtures/releases.json').read_text(encoding='utf-8'))
    if args.candidate_version or args.candidate_commit:
        assert args.candidate_version and args.candidate_commit and re.fullmatch('[a-f0-9]{40}', args.candidate_commit)
        assert args.candidate_version == contracts.get('pending'), 'candidate must match explicit pending release'
        contracts['stable'] = args.candidate_version
        contracts['versions'].append(dict(version=args.candidate_version, commit=args.candidate_commit, profile='stable',
            packages=sorted(path.parent.name for path in ROOT.glob('*/pkg.generated.mbti') if not path.parent.name.startswith('.'))))
    selected = [version for version in contracts['versions'] if bool(version.get('legacy_toolchain')) == args.legacy]
    assert selected, 'no versions selected for this toolchain profile'
    report = {'passed': False, 'versions': [], 'long_test_run': False,
              'toolchain_profile': 'legacy' if args.legacy else 'rc',
              'other_profile_versions': [version['version'] for version in contracts['versions'] if version not in selected]}
    try:
        report['provenance'] = provenance(output)
        request = urllib.request.Request('https://api.github.com/repos/prowk/mooncql/releases/latest',
                                         headers={'User-Agent': 'mooncql-package-acceptance'})
        with urllib.request.urlopen(request, timeout=30) as response:
            latest = json.load(response)['tag_name']
            if latest != 'v' + contracts['stable']:
                # 发布提交无法包含自身 SHA。只允许该提交对应的显式待发布标签过渡，随后另提交固定合同。
                assert latest == 'v' + contracts.get('pending', ''), 'update the stable version contract explicitly'
                tag = subprocess.check_output(['git', 'rev-parse', latest + '^{}'], cwd=ROOT, encoding='utf-8').strip()
                head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, encoding='utf-8').strip()
                assert tag == head, 'pending release transition only applies to exact release commit'
                report['pending_release_transition'] = dict(version=contracts['pending'], commit=head)
        for contract in selected:
            report['versions'].append(accept_version(output / contract['version'], contract, args.run, legacy=args.legacy))
        report['passed'] = True
    finally:
        write_json(output / 'result.json', report)
        print(f'Package acceptance artifacts: {output}', flush=True)


if __name__ == '__main__':
    main()
