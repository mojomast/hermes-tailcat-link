"""Native registration is inert: no files, listeners, helpers or network discovery."""
import argparse
from pathlib import Path

from hermes_sdk import CliArgument, CliContext, Plugin, SetupContext
from hermes_sdk.commands import CliResult

if __package__:
    from . import cli, hermes_adapter as _sdk
else:  # Loaded as a top-level module (for example by pytest collecting this file).
    import sys as _sys
    import types as _types

    _pkg_name = "_tailcat_link_plugin"
    if _pkg_name not in _sys.modules:
        _pkg = _types.ModuleType(_pkg_name)
        _pkg.__path__ = [str(Path(__file__).resolve().parent)]
        _sys.modules[_pkg_name] = _pkg
    cli = __import__(_pkg_name + ".cli", fromlist=["cli"])
    _sdk = __import__(_pkg_name + ".hermes_adapter", fromlist=["hermes_adapter"])

plugin = Plugin()
_sdk.activate(plugin)


def _declare(name, action_parser):
    arguments = []
    mapping = []
    for action in action_parser._actions:
        if isinstance(action, argparse._HelpAction):
            continue
        flag = isinstance(action, argparse._StoreTrueAction)
        arg = CliArgument(
            action.option_strings[0] if action.option_strings else action.dest,
            help=action.help or "",
            flag=flag,
            kind=action.type if action.type in (str, int, float) else str,
        )
        arguments.append(arg)
        mapping.append((action, arg, flag))

    def run(ctx: CliContext, args):
        words = [name]
        for action, arg, flag in mapping:
            value = args.get(arg.dest)
            if value is None or (flag and not value):
                continue
            if flag:
                words.append(action.option_strings[0])
            elif action.option_strings:
                words.append(f"{action.option_strings[0]}={value}")
            else:
                words.append(str(value))
        parser = argparse.ArgumentParser(prog="hermes link")
        cli.setup_parser(parser)
        try:
            parsed = parser.parse_args(words)
            with _sdk.bind(ctx.services):
                cli.dispatch(parsed)
        except SystemExit as exc:
            return CliResult("", int(exc.code or 0))
        return None

    plugin.cli_command(f"link {name}", description=f"Link operator-owned Hermes instances: {name}",
                       arguments=tuple(arguments))(run)


_parser = argparse.ArgumentParser()
cli.setup_parser(_parser)
for _action in _parser._actions:
    if isinstance(_action, argparse._SubParsersAction):
        for _name, _sub in _action.choices.items():
            _declare(_name, _sub)
