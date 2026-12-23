"""``hermes fallback`` subcommand parser."""

from __future__ import annotations


def _cmd_fallback(args):
    from hermes_cli.fallback_cmd import cmd_fallback

    return cmd_fallback(args)


def build_fallback_parser(subparsers) -> None:
    """Attach the ``fallback`` subcommand to ``subparsers``."""
    from hermes_cli.fallback_policy import DEFAULT_POLICY_PATH
    from hermes_cli.subcommands._shared import add_json_flag

    fallback_parser = subparsers.add_parser(
        "fallback", help="Manage fallback providers (tried when the primary model fails)",
        description="Manage the fallback provider chain.  Fallback providers are tried "
            "in order when the primary model fails with rate-limit, overload, or "
            "connection errors.  See: "
            "https://hermes-agent.nousresearch.com/docs/user-guide/features/fallback-providers")
    fallback_subparsers = fallback_parser.add_subparsers(dest="fallback_command")
    list_parser = fallback_subparsers.add_parser(
        "list", aliases=["ls"], help="Show the current fallback chain (default when no subcommand)")
    list_parser.add_argument(
        "--policy", default=None,
        help=f"Model policy that tags each entry's source (default: {DEFAULT_POLICY_PATH})")
    add_parser = fallback_subparsers.add_parser(
        "add",
        help="Append a fallback: the `hermes model` picker, or --provider/--model non-interactively")
    add_parser.add_argument(
        "--provider", default=None,
        help="Provider id for the new entry (requires --model; skips the picker)")
    add_parser.add_argument(
        "--model", default=None,
        help="Model id for the new entry (requires --provider; skips the picker)")
    add_parser.add_argument(
        "--base-url", dest="base_url", default=None,
        help="Endpoint override for the new entry")
    add_parser.add_argument(
        "--api-mode", dest="api_mode", default=None,
        help="API mode for the new entry (e.g. chat_completions)")
    sync_parser = fallback_subparsers.add_parser(
        "sync",
        help="Write the model policy's priority order into fallback_providers (non-interactive)")
    sync_parser.add_argument(
        "--policy", default=None,
        help=f"Path to the model policy JSON (default: {DEFAULT_POLICY_PATH})")
    sync_parser.add_argument(
        "--dry-run", dest="dry_run", action="store_true",
        help="Print the chain the policy yields and write nothing")
    fallback_subparsers.add_parser(
        "remove", aliases=["rm"], help="Pick an entry to delete from the chain")
    fallback_subparsers.add_parser("clear", help="Remove all fallback entries")
    check = fallback_subparsers.add_parser(
        "check", help="Check each fallback entry is usable, without starting an agent session (exit 1 if not)")
    check.add_argument("--live", action="store_true",
                       help="Also send one minimal inference request per entry (on that entry's own provider/model)")
    add_json_flag(check, "Print the results as JSON")
    fallback_parser.set_defaults(func=_cmd_fallback)
