"""Native registration is inert: no files, listeners, helpers or network discovery."""


def register(ctx):
    from .cli import setup_parser, dispatch

    ctx.register_cli_command(
        "link", "Pair operator-owned Hermes instances", setup_parser, dispatch
    )

    def factory(config):
        from .runtime import LinkAdapter

        return LinkAdapter(config)

    ctx.register_platform(
        name="link",
        label="Instance linking",
        adapter_factory=factory,
        check_fn=lambda: True,
        required_env=[],
        install_hint="Run hermes link setup with a compatible helper",
        allow_update_command=False,
    )
