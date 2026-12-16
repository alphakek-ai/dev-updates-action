import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import summarize

UPDATE = {'dev': '**Faster sync**\n\n- ⚡ `sync_all` batches writes\n',
          'community': '**Faster sync**\n\n- ⚡ Your data syncs faster\n'}
SUCCESS = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False})


def agent(update=UPDATE, stdout=SUCCESS, check=None):
    """Fake CLI run that writes <mode>.md in its working directory like the agent does."""
    def run(command, **kwargs):
        if check:
            check(command, **kwargs)
        for mode, markdown in (update or {}).items():
            (Path(kwargs['cwd']) / f'{mode}.md').write_text(markdown)
        return SimpleNamespace(stdout=stdout)
    return run


@pytest.fixture
def generation(monkeypatch, tmp_path):
    for key, value in {'HAS_DEV': 'true', 'HAS_COMMUNITY': 'true', 'BEFORE': 'before', 'AFTER': 'after',
                       'TITLE_STYLE': 'short', 'MAX_BULLETS': '5', 'DEV_RULES': 'technical',
                       'COMMUNITY_RULES': 'user benefits', 'GH_TOKEN': 'must-not-leak',
                       'UPDATE_DIR': str(tmp_path / 'work'),
                       'TELEGRAM_BOT_TOKEN': 'must-not-leak', 'CLAUDE_CODE_OAUTH_TOKEN': 'test-oauth'}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(summarize.subprocess, 'check_output', lambda *args, **kwargs: 'change context')
    return tmp_path / 'work'


def test_agent_is_locked_down_to_reading_writing_update_and_checking(generation, monkeypatch):
    def check(command, **kwargs):
        option = lambda name: command[command.index(name) + 1]
        script = f"{sys.executable} {Path(summarize.__file__).with_name('submit.py').resolve()}"
        settings = json.loads(option('--settings'))
        assert '--safe-mode' not in command and option('--setting-sources') == ''
        assert option('--permission-mode') == 'dontAsk'
        assert option('--tools') == 'Read,Grep,Glob,Write,Bash'
        assert option('--mcp-config') == '{"mcpServers":{}}' and '--strict-mcp-config' in command
        assert settings['permissions']['allow'] == [
            'Read', 'Grep', 'Glob', f'Edit(/{generation}/dev.md)', f'Edit(/{generation}/community.md)', f'Bash({script})']
        assert settings['hooks'] == {
            'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': script + ' --guard'}]}],
            'Stop': [{'hooks': [{'type': 'command', 'command': script + ' --hook'}]}]}
        assert 'GH_TOKEN' not in kwargs['env'] and 'TELEGRAM_BOT_TOKEN' not in kwargs['env']
        assert kwargs['env']['CLAUDE_CODE_OAUTH_TOKEN'] == 'test-oauth'
        assert kwargs['cwd'] == generation
        assert 'change context' in kwargs['input'] and script in kwargs['input']
    monkeypatch.setattr(summarize.subprocess, 'run', agent(check=check))
    summarize.generate()
    assert {mode: (generation / f'{mode}.md').read_text() for mode in UPDATE} == UPDATE


@pytest.mark.parametrize('stdout', [
    {'type': 'result', 'subtype': 'error_max_turns', 'is_error': True},
    {'type': 'result', 'subtype': 'success', 'is_error': True},
    {'subtype': 'success'}, [], None, [{'type': 'assistant'}],
    [{'type': 'result', 'subtype': 'error_max_turns', 'is_error': True}],
])
def test_failed_generation_is_rejected(generation, monkeypatch, stdout):
    monkeypatch.setattr(summarize.subprocess, 'run', agent(stdout=json.dumps(stdout)))
    with pytest.raises((ValueError, RuntimeError)):
        summarize.generate()


@pytest.mark.parametrize('update', [
    None,  # The agent never wrote the file.
    {'dev': 'x' * 1001, 'community': UPDATE['community']},
])
def test_invalid_update_fails_generation(generation, monkeypatch, update):
    monkeypatch.setattr(summarize.subprocess, 'run', agent(update=update))
    with pytest.raises(ValueError, match='invalid'):
        summarize.generate()


@pytest.mark.parametrize('terminal_only', [False, True])
def test_captured_cli_response_is_accepted(generation, monkeypatch, terminal_only):
    # Captured 2026-09-23 with CLI 2.1.270 on backend 7d35dde6..6bf8f831.
    # Preserve event order and result fields; remove message/account/session data
    # and replace summary text. Replay also covers the single-result output mode.
    response = json.loads((Path(__file__).parent / 'fixtures/claude-2.1.270-generation.json').read_text())
    if terminal_only:
        response = response[-1]
    monkeypatch.setattr(summarize.subprocess, 'run', agent(stdout=json.dumps(response)))
    summarize.generate()
    assert {mode: (generation / f'{mode}.md').read_text() for mode in UPDATE} == UPDATE


def test_stale_update_from_a_previous_run_is_not_reused(generation, monkeypatch):
    generation.mkdir()
    (generation / 'dev.md').write_text(UPDATE['dev'])
    monkeypatch.setattr(summarize.subprocess, 'run', agent(update=None))
    with pytest.raises(ValueError, match='does not exist'):
        summarize.generate()


def test_large_range_has_bounded_prompt(generation, monkeypatch):
    monkeypatch.setattr(summarize.subprocess, 'check_output', lambda *args, **kwargs: 'large diff\n' * 100000)
    def check(command, **kwargs):
        assert len(kwargs['input'].encode()) < 85000
        assert '[Truncated;' in kwargs['input']
    monkeypatch.setattr(summarize.subprocess, 'run', agent(check=check))
    summarize.generate()
    assert (generation / 'diff.patch').stat().st_size > 65536


@pytest.mark.parametrize('secret', ['test-oauth', 'sk-ant-' + 'sensitive-token-' * 4])
def test_credentials_in_model_output_are_not_saved(generation, monkeypatch, secret):
    update = {**UPDATE, 'community': f'**Update**\n\n- {secret}\n'}
    monkeypatch.setattr(summarize.subprocess, 'run', agent(update=update))
    with pytest.raises(ValueError, match='credential'):
        summarize.generate()
    assert not list(generation.glob('*.md'))


def test_literal_credential_prefix_is_not_treated_as_a_secret(generation, monkeypatch):
    update = {**UPDATE, 'dev': '**Update**\n\n- Validate the sk-ant- prefix\n'}
    monkeypatch.setattr(summarize.subprocess, 'run', agent(update=update))
    summarize.generate()
    assert 'sk-ant-' in (generation / 'dev.md').read_text()


def test_non_utf8_diff_is_decoded_without_blocking_generation(generation, monkeypatch):
    # Execute a real subprocess with invalid UTF-8 output using the same decoding options.
    import subprocess
    import sys
    real_run = subprocess.run
    def source(command, **kwargs):
        return real_run([sys.executable, '-c', "import sys; sys.stdout.buffer.write(b'caf\\xe9')"],
                        stdout=subprocess.PIPE, check=True, **kwargs).stdout
    monkeypatch.setattr(summarize.subprocess, 'check_output', source)
    def check(command, **kwargs):
        assert 'caf�' in kwargs['input']
    monkeypatch.setattr(summarize.subprocess, 'run', agent(check=check))
    summarize.generate()


def test_custom_gateway_forwards_env_maps_aesoteric_key_and_drops_oauth(generation, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_BASE_URL', ' https://api.aesoteric.ai/ ')
    monkeypatch.setenv('AESOTERIC_API_KEY', ' sk-aesoteric-test-key-0123456789abcdef\n')
    monkeypatch.setenv('ANTHROPIC_MODEL', 'test-model')
    monkeypatch.setenv('ANTHROPIC_DEFAULT_HAIKU_MODEL', 'test-model')
    monkeypatch.setenv('CLAUDE_CODE_SUBAGENT_MODEL', 'test-model')
    monkeypatch.setenv('CLAUDE_CODE_AUTO_COMPACT_WINDOW', '900000')
    monkeypatch.setenv('CLAUDE_CODE_PROMPT_CACHE_TTL', '1h')
    monkeypatch.setenv('CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL', '1h')
    monkeypatch.setenv('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', '   ')

    def check(command, **kwargs):
        env = kwargs['env']
        assert env['ANTHROPIC_BASE_URL'] == 'https://api.aesoteric.ai'
        assert env['ANTHROPIC_AUTH_TOKEN'] == 'sk-aesoteric-test-key-0123456789abcdef'
        assert env['ANTHROPIC_MODEL'] == 'test-model'
        assert env['ANTHROPIC_DEFAULT_HAIKU_MODEL'] == 'test-model'
        assert env['CLAUDE_CODE_SUBAGENT_MODEL'] == 'test-model'
        assert env['CLAUDE_CODE_AUTO_COMPACT_WINDOW'] == '900000'
        assert env['CLAUDE_CODE_PROMPT_CACHE_TTL'] == '1h'
        assert env['CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL'] == '1h'
        assert env['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'] == '1'
        assert 'CLAUDE_CODE_OAUTH_TOKEN' not in env
        assert 'AESOTERIC_API_KEY' not in env
        assert 'GH_TOKEN' not in env and 'TELEGRAM_BOT_TOKEN' not in env

    monkeypatch.setattr(summarize.subprocess, 'run', agent(check=check))
    summarize.generate()


@pytest.mark.parametrize('env_var', ['AESOTERIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN'])
def test_gateway_tokens_without_base_url_are_rejected(generation, monkeypatch, env_var):
    monkeypatch.delenv('CLAUDE_CODE_OAUTH_TOKEN', raising=False)
    monkeypatch.delenv('ANTHROPIC_BASE_URL', raising=False)
    monkeypatch.setenv(env_var, 'sk-gateway-test-key-0123456789abcdef')
    with pytest.raises(ValueError, match='ANTHROPIC_BASE_URL'):
        summarize.generate()


@pytest.mark.parametrize('bad_url', [
    'http://api.aesoteric.ai',
    'http://169.254.169.254/latest/meta-data',
    'https://user:pass@api.aesoteric.ai',
    'https://api.aesoteric.ai?foo=bar',
    'https://api.aesoteric.ai/v1?',
    'https://api.aesoteric.ai#frag',
    'https://api.aesoteric.ai/v1#',
    'https://api.aesoteric.ai:abc',
    'https://api.aesoteric.ai/bad url',
    'not-a-url',
])
def test_invalid_base_url_is_rejected(generation, monkeypatch, bad_url):
    monkeypatch.setenv('ANTHROPIC_BASE_URL', bad_url)
    monkeypatch.setenv('AESOTERIC_API_KEY', 'sk-gateway-test-key-0123456789abcdef')
    with pytest.raises(ValueError, match='ANTHROPIC_BASE_URL'):
        summarize.generate()


def test_whitespace_only_base_url_is_treated_as_unset_and_not_forwarded(generation, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_BASE_URL', '   ')

    def check(command, **kwargs):
        assert 'ANTHROPIC_BASE_URL' not in kwargs['env']
        assert kwargs['env']['CLAUDE_CODE_OAUTH_TOKEN'] == 'test-oauth'

    monkeypatch.setattr(summarize.subprocess, 'run', agent(check=check))
    summarize.generate()


def test_base_url_without_gateway_credential_is_rejected(generation, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'https://api.aesoteric.ai')
    monkeypatch.delenv('AESOTERIC_API_KEY', raising=False)
    monkeypatch.setenv('ANTHROPIC_AUTH_TOKEN', '   ')
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    # Even when CLAUDE_CODE_OAUTH_TOKEN is set, it must not be forwarded to a 3P gateway.
    with pytest.raises(ValueError, match='ANTHROPIC_BASE_URL requires'):
        summarize.generate()


@pytest.mark.parametrize('pair', [
    {'ANTHROPIC_AUTH_TOKEN': 'bearer-token-value', 'ANTHROPIC_API_KEY': 'x-api-key-value'},
    {'AESOTERIC_API_KEY': 'aesoteric-key-value', 'ANTHROPIC_AUTH_TOKEN': 'bearer-token-value'},
    {'AESOTERIC_API_KEY': 'aesoteric-key-value', 'ANTHROPIC_API_KEY': 'x-api-key-value'},
])
def test_conflicting_dual_gateway_credentials_are_rejected(generation, monkeypatch, pair):
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'https://api.aesoteric.ai')
    for k, v in pair.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValueError, match='only one of'):
        summarize.generate()


def test_oauth_wins_when_stray_anthropic_api_key_is_present_without_base_url(generation, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'stray-org-api-key-value')

    def check(command, **kwargs):
        assert kwargs['env']['CLAUDE_CODE_OAUTH_TOKEN'] == 'test-oauth'
        assert 'ANTHROPIC_API_KEY' not in kwargs['env']

    monkeypatch.setattr(summarize.subprocess, 'run', agent(check=check))
    summarize.generate()


@pytest.mark.parametrize('var,bad_val', [
    ('CLAUDE_CODE_AUTO_COMPACT_WINDOW', 'abc'),
    ('CLAUDE_CODE_AUTO_COMPACT_WINDOW', '0'),
    ('CLAUDE_CODE_MAX_CONTEXT_TOKENS', '-100'),
])
def test_invalid_numeric_context_window_is_rejected(generation, monkeypatch, var, bad_val):
    monkeypatch.setenv(var, bad_val)
    with pytest.raises(ValueError, match='positive integer'):
        summarize.generate()


@pytest.mark.parametrize('var', ['CLAUDE_CODE_PROMPT_CACHE_TTL', 'CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL'])
@pytest.mark.parametrize('ttl', ['5m', '1h', ' 1h '])
def test_valid_prompt_cache_ttl_is_forwarded(var, ttl):
    env = summarize.build_env({'CLAUDE_CODE_OAUTH_TOKEN': 'test-oauth', var: ttl})
    assert env[var] == ttl.strip()


def test_whitespace_only_prompt_cache_ttl_is_ignored():
    env = summarize.build_env({
        'CLAUDE_CODE_OAUTH_TOKEN': 'test-oauth',
        'CLAUDE_CODE_PROMPT_CACHE_TTL': '   ',
        'CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL': '',
    })
    assert 'CLAUDE_CODE_PROMPT_CACHE_TTL' not in env
    assert 'CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL' not in env


@pytest.mark.parametrize('var', ['CLAUDE_CODE_PROMPT_CACHE_TTL', 'CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL'])
@pytest.mark.parametrize('bad_ttl', ['2h', '60m', '1H', '5M', '3600', 'invalid'])
def test_invalid_prompt_cache_ttl_is_rejected(var, bad_ttl):
    with pytest.raises(ValueError, match=f'{var} must be one of 5m, 1h'):
        summarize.build_env({'CLAUDE_CODE_OAUTH_TOKEN': 'test-oauth', var: bad_ttl})


def test_very_short_secret_value_does_not_false_positive_substring_guard(generation, monkeypatch):
    monkeypatch.setenv('CLAUDE_CODE_OAUTH_TOKEN', 'the')
    monkeypatch.setattr(summarize.subprocess, 'run', agent(update={
        'dev': '**Update**\n\n- Improved the sync loop\n',
        'community': '**Update**\n\n- Faster sync for the app\n',
    }))
    summarize.generate()
    assert (generation / 'dev.md').exists()


@pytest.mark.parametrize('env_var,secret', [
    ('AESOTERIC_API_KEY', 'custom-aesoteric-secret'),
    ('AESOTERIC_API_KEY', 'custom-aesoteric-secret\n'),
    ('ANTHROPIC_AUTH_TOKEN', 'custom-bearer-secret'),
    ('ANTHROPIC_API_KEY', 'custom-x-api-key-secret'),
    ('AESOTERIC_API_KEY', 'sk-' + 'a1b2c3d4e5' * 3),
])
def test_gateway_credentials_in_model_output_are_refused(generation, monkeypatch, env_var, secret):
    monkeypatch.delenv('CLAUDE_CODE_OAUTH_TOKEN', raising=False)
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'https://api.aesoteric.ai')
    monkeypatch.setenv(env_var, secret)
    update = {**UPDATE, 'community': f'**Update**\n\n- {secret.strip()}\n'}
    monkeypatch.setattr(summarize.subprocess, 'run', agent(update=update))
    with pytest.raises(ValueError, match='credential'):
        summarize.generate()
    assert not list(generation.glob('*.md'))


def test_whitespace_only_secret_env_does_not_reject_valid_summary(generation, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', '   ')
    monkeypatch.setattr(summarize.subprocess, 'run', agent())
    summarize.generate()
    assert (generation / 'dev.md').exists()


def test_generic_sk_token_in_model_output_is_refused(generation, monkeypatch):
    leaked = 'sk-' + 'z9y8x7w6v5' * 3
    update = {**UPDATE, 'dev': f'**Update**\n\n- {leaked}\n'}
    monkeypatch.setattr(summarize.subprocess, 'run', agent(update=update))
    with pytest.raises(ValueError, match='credential'):
        summarize.generate()
    assert not list(generation.glob('*.md'))


@pytest.mark.parametrize('identifier', [
    'task-cancellation-handler-refactor',
    'disk-cleanup-background-worker',
    'flask-sqlalchemy-session-fix',
    'mask-sensitive-header-values',
    'Validate the sk- key prefix',
])
def test_hyphenated_identifiers_ending_in_sk_are_not_false_positives(generation, monkeypatch, identifier):
    update = {**UPDATE, 'dev': f'**Update**\n\n- {identifier}\n'}
    monkeypatch.setattr(summarize.subprocess, 'run', agent(update=update))
    summarize.generate()
    assert identifier in (generation / 'dev.md').read_text()
