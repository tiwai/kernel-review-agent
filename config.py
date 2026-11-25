"""Configuration management for kernel review agent."""

import os
import sys
import json


def find_prompts_directory():
    """
    Find the prompts directory in various installation locations.

    Checks in order:
    1. Relative to this config.py file (development/local install)
    2. System-wide installation (/usr/share/kernel-review-agent/prompts)
    3. User installation (~/.local/share/kernel-review-agent/prompts)
    4. Python package data directory

    Returns:
        str: Path to prompts directory
    """
    # Method 1: Relative to config.py (development, local install)
    config_dir = os.path.dirname(os.path.abspath(__file__))
    local_prompts = os.path.join(config_dir, 'prompts')
    if os.path.isdir(local_prompts):
        return local_prompts

    # Method 2: System-wide installation
    system_prompts = '/usr/share/kernel-review-agent/prompts'
    if os.path.isdir(system_prompts):
        return system_prompts

    # Method 3: User installation
    user_prompts = os.path.expanduser('~/.local/share/kernel-review-agent/prompts')
    if os.path.isdir(user_prompts):
        return user_prompts

    # Method 4: Python package data (when installed via pip)
    try:
        import pkg_resources
        pkg_prompts = pkg_resources.resource_filename('kernel_review_agent', 'prompts')
        if os.path.isdir(pkg_prompts):
            return pkg_prompts
    except (ImportError, Exception):
        pass

    # Fallback: Return local path even if it doesn't exist
    # (will be caught by validation in main script)
    return local_prompts


def load_config_file(config_path):
    """
    Load configuration from JSON file.

    Args:
        config_path: Path to JSON config file

    Returns:
        dict: Configuration dictionary, or {} if file doesn't exist or is invalid
    """
    if not os.path.isfile(config_path):
        return {}

    try:
        with open(config_path, 'r') as f:
            config = json.load(f)
            return config if isinstance(config, dict) else {}
    except (json.JSONDecodeError, IOError) as e:
        print(f"Warning: Failed to load config file {config_path}: {e}", file=sys.stderr)
        return {}


def load_configuration():
    """
    Load configuration from system and user config files.

    Configuration is loaded in this order (later overrides earlier):
    1. Hardcoded defaults (in this file)
    2. System-wide config: /etc/kernel-review-agent/config.json
    3. User config: ~/.config/kernel-review-agent/config.json

    Returns:
        dict: Merged configuration
    """
    # Start with hardcoded defaults
    config = {
        # LLM API defaults
        'DEFAULT_HOST': 'localhost',
        'DEFAULT_PORT': 8080,
        'DEFAULT_API_KEY': 'dummy',
        'DEFAULT_MODEL': 'gpt-4',

        # Prompt set configuration
        'DEFAULT_PROMPT_SET': 'auto',  # 'auto', 'default', 'small', or custom name
        'PROMPT_SET_MAPPING_FILE': 'prompt-sets.json',

        # LLM parameters
        'DEFAULT_MAX_TOKENS': 16000,

        # Task-specific token limits
        'CATEGORIZE_MAX_TOKENS': 8000,
        'ANALYZE_MAX_TOKENS': 16000,
        'VERIFY_MAX_TOKENS': 16000,

        # Thinking level override for the verification phase (None = server default)
        'VERIFY_REASONING_EFFORT': None,         # 'none', 'low', 'medium', 'high' or 'xhigh'
        'CHAT_TEMPLATE_KWARGS': False,           # also send the effort levels as chat_template_kwargs

        # Later-fix check: is a finding already fixed on origin/<TARGET_BRANCH> or upstream?
        'FIX_CHECK': True,
        'TARGET_BRANCH': None,            # overridden by --target-branch / $TARGET

        # Response truncation detection
        'TRUNCATION_WARNING_THRESHOLD': 0.95,

        # Retry configuration
        'MAX_RETRIES': 1,
        'RETRY_DELAY': 1.0,
        'RETRY_BACKOFF': 2.0,

        # Timeout configuration
        'LLM_TIMEOUT': 300,
        'CONNECT_TIMEOUT': 10,

        # Re-evaluation: re-run if no issues found within this many seconds (0 = disabled)
        'REEVALUATION_TIME_THRESHOLD': 0,

        # Tool calling: maximum number of tool-call iterations per step
        'MAX_TOOL_ITERATIONS': 10,

        # Fix patch proposals: ask LLM to propose fix patches for verified findings
        'PROPOSE_FIXES': False,

        # Output timestamps: prefix each line with HH:MM:SS
        'TIMESTAMPS': False,

        # Host reset configuration (LLM server recovery)
        'ENABLE_HOST_RESET': False,          # Enable auto-reset on fatal errors
        'HOST_RESET_FALLBACK_MODEL': None,   # Fallback model (None = use provider default)
        'HOST_RESET_MAX_ATTEMPTS': 0,        # Max reset attempts per operation (0 = unlimited)

        # Upstream review mode: enable commit message, Fixes: tag, and subjective checks
        'UPSTREAM_REVIEW': False,

        # Output defaults
        'DEFAULT_OUTPUT_DIR': '.',
        # Which commit ID reviews are filed under: 'commit' (the reviewed commit)
        # or 'distro' (the commit named by its distro-commit tag, e.g. the
        # kernel-source.git commit for an expanded SUSE tree)
        'REVIEW_KEY': 'commit',

        # Debug options
        'DEBUG_DUMP_DIR': 'debug_dumps',

        # Repository paths for backport verification
        'PATCH_REPO': None,               # Path to intermediate patch repository (e.g. kernel-source)
        'UPSTREAM_REPO': None,            # Path to upstream Linux kernel repo
        # Deprecated aliases (still accepted for backward compatibility)
        'SUSE_KERNEL_SOURCE_REPO': None,
        'UPSTREAM_LINUX_REPO': None,
    }

    # Load system-wide config
    system_config_paths = [
        '/etc/kernel-review-agent/config.json',
        '/usr/local/etc/kernel-review-agent/config.json',
    ]

    for system_path in system_config_paths:
        system_config = load_config_file(system_path)
        if system_config:
            config.update(system_config)
            break  # Use first found system config

    # Load user config (overrides system config)
    user_config_path = os.path.expanduser('~/.config/kernel-review-agent/config.json')
    user_config = load_config_file(user_config_path)
    if user_config:
        config.update(user_config)

    # Resolve backward-compat keys: prefer new generic names, fall back to old SUSE-specific names
    if not config.get('PATCH_REPO') and config.get('SUSE_KERNEL_SOURCE_REPO'):
        config['PATCH_REPO'] = config['SUSE_KERNEL_SOURCE_REPO']
    if not config.get('UPSTREAM_REPO') and config.get('UPSTREAM_LINUX_REPO'):
        config['UPSTREAM_REPO'] = config['UPSTREAM_LINUX_REPO']

    if config.get('REVIEW_KEY') not in ('commit', 'distro'):
        print(f"Warning: invalid REVIEW_KEY {config.get('REVIEW_KEY')!r} "
              "(expected 'commit' or 'distro'); using 'commit'", file=sys.stderr)
        config['REVIEW_KEY'] = 'commit'

    return config


# Load configuration from files
_config = load_configuration()

# Installation directory (where this config.py is located)
INSTALL_DIR = os.path.dirname(os.path.abspath(__file__))

# Default prompts directory
# Can be overridden with --prompts-dir command-line option
DEFAULT_PROMPTS_DIR = find_prompts_directory()

# Export configuration values
DEFAULT_HOST = _config['DEFAULT_HOST']
DEFAULT_PORT = _config['DEFAULT_PORT']
DEFAULT_API_KEY = _config['DEFAULT_API_KEY']
DEFAULT_MODEL = _config['DEFAULT_MODEL']
DEFAULT_PROMPT_SET = _config['DEFAULT_PROMPT_SET']
PROMPT_SET_MAPPING_FILE = _config['PROMPT_SET_MAPPING_FILE']
DEFAULT_MAX_TOKENS = _config['DEFAULT_MAX_TOKENS']
CATEGORIZE_MAX_TOKENS = _config['CATEGORIZE_MAX_TOKENS']
ANALYZE_MAX_TOKENS = _config['ANALYZE_MAX_TOKENS']
VERIFY_MAX_TOKENS = _config['VERIFY_MAX_TOKENS']
VERIFY_REASONING_EFFORT = _config['VERIFY_REASONING_EFFORT']
CHAT_TEMPLATE_KWARGS = _config['CHAT_TEMPLATE_KWARGS']
FIX_CHECK = _config['FIX_CHECK']
TARGET_BRANCH = _config['TARGET_BRANCH']
TRUNCATION_WARNING_THRESHOLD = _config['TRUNCATION_WARNING_THRESHOLD']
MAX_RETRIES = _config['MAX_RETRIES']
RETRY_DELAY = _config['RETRY_DELAY']
RETRY_BACKOFF = _config['RETRY_BACKOFF']
LLM_TIMEOUT = _config['LLM_TIMEOUT']
CONNECT_TIMEOUT = _config['CONNECT_TIMEOUT']
DEFAULT_OUTPUT_DIR = _config['DEFAULT_OUTPUT_DIR']
REVIEW_KEY = _config['REVIEW_KEY']
DEBUG_DUMP_DIR = _config['DEBUG_DUMP_DIR']
PATCH_REPO = _config['PATCH_REPO']
UPSTREAM_REPO = _config['UPSTREAM_REPO']
# Deprecated aliases kept for backward compatibility
SUSE_KERNEL_SOURCE_REPO = _config['SUSE_KERNEL_SOURCE_REPO']
UPSTREAM_LINUX_REPO = _config['UPSTREAM_LINUX_REPO']
REEVALUATION_TIME_THRESHOLD = _config['REEVALUATION_TIME_THRESHOLD']
MAX_TOOL_ITERATIONS = _config['MAX_TOOL_ITERATIONS']
PROPOSE_FIXES = _config['PROPOSE_FIXES']
TIMESTAMPS = _config['TIMESTAMPS']
ENABLE_HOST_RESET = _config['ENABLE_HOST_RESET']
HOST_RESET_FALLBACK_MODEL = _config['HOST_RESET_FALLBACK_MODEL']
HOST_RESET_MAX_ATTEMPTS = _config['HOST_RESET_MAX_ATTEMPTS']
UPSTREAM_REVIEW = _config['UPSTREAM_REVIEW']
