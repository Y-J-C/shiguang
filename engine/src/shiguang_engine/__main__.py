"""Offline engine entry point."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path

from . import __version__
from .contracts import Health


def _positive_pid(value):
    try:
        pid = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("PID must be a positive integer") from None
    if pid <= 0:
        raise argparse.ArgumentTypeError("PID must be a positive integer")
    return pid


def _mcp_restore_error_code(error):
    if isinstance(error, RuntimeError):
        code = str(error)
        return code if code in {"port_in_use", "port_forbidden", "missing_token", "vault_unavailable"} else "mcp_restore_failed"
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, OSError):
        return "system_error"
    return "mcp_restore_failed"


def _capture_restore_error_code(error):
    if isinstance(error, RuntimeError):
        code = str(error)
        if code in {"Capture is unavailable", "Capture pause is unavailable"}:
            return "capture_unavailable"
        return "capture_restore_failed"
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, OSError):
        return "system_error"
    return "capture_restore_failed"


def main() -> None:
    parser = argparse.ArgumentParser(description="Shiguang local engine")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--self-check", action="store_true", help="return offline scaffold health")
    commands = parser.add_subparsers(dest="command")
    serve = commands.add_parser("serve", help="start the engine with a private stdout handshake")
    serve.add_argument("--data-dir", type=Path, required=True)
    serve.add_argument("--desktop-origin", action="append", default=[])
    serve.add_argument("--enable-capture", action="store_true")
    serve.add_argument("--exclude-pid", type=_positive_pid, action="append", default=[])
    serve.add_argument("--ocr-backend", choices=["auto", "rapidocr", "paddle"], default="auto")
    serve.add_argument("--ocr-device", choices=["auto", "cuda", "cpu"], default="auto")
    serve.add_argument("--managed", action="store_true", help="use offline configuration and exit on stdin EOF")
    serve.add_argument("--service-config", type=Path)
    serve.add_argument("--mcp-window-hours", type=float)
    serve.add_argument("--mcp-dataset", choices=["shiguang-local-capture-v1", "shiguang-synthetic-v1"])
    serve.add_argument("--mcp-text", action="store_true")
    serve.add_argument("--mcp-host", default="127.0.0.1")
    serve.add_argument("--mcp-port", type=int, default=0)
    serve.add_argument("--mcp-path", default="/mcp")
    serve.add_argument("--mcp-allowed-host", action="append", default=[])
    serve.add_argument("--mcp-auth-header")
    serve.add_argument("--mcp-vault-token", action="store_true")
    serve.add_argument("--vision-endpoint")
    serve.add_argument("--vision-model", default="qwen3.8")
    serve.add_argument("--vision-vault-key", action="store_true")
    serve.add_argument("--allow-remote-vision", action="store_true")
    vault_set = commands.add_parser("vault-set", help="store a Shiguang credential in Windows Vault without echoing")
    vault_set.add_argument("--service", choices=["Shiguang.Vision", "Shiguang.MCP"], required=True)
    account_group = vault_set.add_mutually_exclusive_group(required=True)
    account_group.add_argument("--account")
    account_group.add_argument("--vision-endpoint")
    args = parser.parse_args()
    if args.self_check:
        print(json.dumps(asdict(Health(status="scaffold", version=__version__))))
    elif args.command == "serve":
        _serve(args)
    elif args.command == "vault-set":
        _vault_set(args)
    else:
        parser.print_help()


def _vault_set(args):
    import getpass
    from hashlib import sha256
    import sys

    from .credentials import WindowsVault
    from .mcp.vision import Vision

    if args.vision_endpoint:
        if args.service != "Shiguang.Vision":
            raise SystemExit("--vision-endpoint requires --service Shiguang.Vision")
        Vision(args.vision_endpoint)
        account = sha256(args.vision_endpoint.encode()).hexdigest()
    else:
        account = args.account
    secret = sys.stdin.readline().rstrip("\r\n") if not sys.stdin.isatty() else getpass.getpass("Secret: ")
    if not secret or any(not 33 <= ord(char) <= 126 for char in secret):
        raise SystemExit("Expected a non-empty ASCII secret")
    try:
        WindowsVault().set(args.service, account, secret)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
    print(json.dumps({"stored": True, "service": args.service, "account": account}))


def _serve(args):
    from hashlib import sha256
    import sys
    from threading import Thread

    from .api.server import LocalServer
    from .capture.pipeline import CapturePipeline
    from .capture.grabber import WindowsGDI
    from .config import EngineConfig
    from .credentials import WindowsVault
    from .mcp.server import Service
    from .mcp.tools import Scope, Tools
    from .mcp.vision import Vision
    from .mcp_config import CaptureConfig, McpConfig, StoragePolicy, load_service_config
    from .privacy.capture_policy import PrivacyConfig
    from .storage.database import Storage

    storage = Storage(EngineConfig(args.data_dir).data_dir)
    capture_config = CaptureConfig()
    privacy_config = PrivacyConfig()
    storage_policy = StoragePolicy()
    display_enumerator = WindowsGDI().displays
    capture_kwargs = {}
    capture_factory = (lambda: CapturePipeline.windows(
        storage, ocr_backend=args.ocr_backend, ocr_device=args.ocr_device,
        excluded_pids=frozenset(args.exclude_pid),
        **capture_kwargs,
    )) if args.enable_capture else None
    try:
        scope = None
        vision = None
        mcp_kwargs = {}
        service_config_path = args.service_config
        mcp_config = None
        has_cli_mcp_or_vision = any((
            args.mcp_window_hours is not None, args.mcp_dataset is not None, args.mcp_text,
            args.mcp_host != "127.0.0.1", args.mcp_port != 0, args.mcp_path != "/mcp",
            bool(args.mcp_allowed_host), args.mcp_auth_header is not None, args.mcp_vault_token,
            args.vision_endpoint is not None, args.vision_model != "qwen3.8",
            args.vision_vault_key, args.allow_remote_vision,
        ))

        def make_vision(endpoint, model, vault_key, allow_remote, timeout=30, max_tokens=256, enable_thinking=None):
            def read_key():
                account = sha256(endpoint.encode()).hexdigest()
                key = WindowsVault().get("Shiguang.Vision", account)
                if not key:
                    raise ValueError("Missing vision key")
                return key

            return Vision(
                endpoint,
                model=model,
                timeout=timeout,
                max_tokens=max_tokens,
                enable_thinking=enable_thinking,
                api_key=read_key if vault_key else None,
                remote_allowed=lambda: allow_remote,
            )

        def read_mcp_vault_token():
            token = WindowsVault().get("Shiguang.MCP", "default")
            return token

        def write_mcp_vault_token(token):
            WindowsVault().set("Shiguang.MCP", "default", token)

        def managed_default_mcp():
            default_scope = Scope(
                "shiguang-local-capture-v1", hours=24, text=False,
                allow_titles=False, allow_uia=False, allow_ocr=False,
                allow_ocr_lines=False, allow_visual=False,
                use_default_exclusions=True, redact_sensitive=True,
            )
            default_config = McpConfig(
                scope=default_scope, host="127.0.0.1", port=8765, path="/mcp",
                allowed_hosts=(), auth_header=None, vault_token=True, enabled=False,
            )
            default_kwargs = {
                "host": default_config.host, "port": default_config.port, "path": default_config.path,
                "allowed_hosts": default_config.allowed_hosts, "auth_header": default_config.auth_header,
                "allow_lan": default_config.allow_lan,
                "token_provider": read_mcp_vault_token, "token_writer": write_mcp_vault_token,
                "bind_on_enable": True,
            }
            return default_config, default_scope, default_kwargs

        def configured_mcp(config):
            return config, config.scope, {
                "host": config.host,
                "port": config.port,
                "path": config.path,
                "allowed_hosts": config.allowed_hosts,
                "auth_header": config.auth_header,
                "allow_lan": config.allow_lan,
                "token_provider": read_mcp_vault_token if config.vault_token else None,
                "token_writer": write_mcp_vault_token if config.vault_token else None,
                "bind_on_enable": args.managed,
            }

        if args.service_config is not None:
            if has_cli_mcp_or_vision:
                raise ValueError("Do not mix --service-config with CLI MCP or vision flags")
            service = load_service_config(args.service_config)
            capture_config = service.capture or CaptureConfig()
            privacy_config = service.privacy or PrivacyConfig()
            storage_policy = service.storage or StoragePolicy()
            if service.mcp is not None:
                mcp_config, scope, mcp_kwargs = configured_mcp(service.mcp)
            elif args.managed:
                mcp_config, scope, mcp_kwargs = managed_default_mcp()
            if service.vision is not None:
                vision = make_vision(
                    service.vision.endpoint,
                    service.vision.model,
                    service.vision.vault_key,
                    service.vision.allow_remote,
                    service.vision.timeout,
                    service.vision.max_tokens,
                    service.vision.enable_thinking,
                )
        else:
            if args.managed:
                from os import environ
                mcp_config, scope, mcp_kwargs = managed_default_mcp()
                configured_path = environ.get("SHIGUANG_SERVICE_CONFIG")
                if not configured_path:
                    local_app_data = environ.get("LOCALAPPDATA")
                    if local_app_data:
                        configured_path = str(Path(local_app_data) / "Shiguang" / "service-config.json")
                if configured_path:
                    service_config_path = Path(configured_path)
                if service_config_path is not None and service_config_path.exists():
                    loaded = load_service_config(service_config_path)
                    capture_config = loaded.capture or CaptureConfig()
                    privacy_config = loaded.privacy or PrivacyConfig()
                    storage_policy = loaded.storage or StoragePolicy()
                    if loaded.mcp is not None:
                        mcp_config, scope, mcp_kwargs = configured_mcp(loaded.mcp)
            else:
                if args.mcp_window_hours is not None or args.mcp_dataset is not None or args.mcp_text:
                    scope = Scope(args.mcp_dataset, hours=args.mcp_window_hours, text=args.mcp_text)
                if (args.vision_endpoint or args.allow_remote_vision or args.vision_vault_key) and scope is None:
                    raise ValueError("Vision requires an explicit MCP scope")
                if (args.vision_vault_key or args.allow_remote_vision) and not args.vision_endpoint:
                    raise ValueError("Vision options require an explicit endpoint")
                if args.vision_endpoint:
                    vision = make_vision(
                        args.vision_endpoint,
                        args.vision_model,
                        args.vision_vault_key,
                        args.allow_remote_vision,
                    )
                if scope is not None:
                    mcp_kwargs = {
                        "host": args.mcp_host,
                        "port": args.mcp_port,
                        "path": args.mcp_path,
                        "allowed_hosts": args.mcp_allowed_host,
                        "auth_header": args.mcp_auth_header,
                        "token_provider": read_mcp_vault_token if args.mcp_vault_token else None,
                        "token_writer": write_mcp_vault_token if args.mcp_vault_token else None,
                        "bind_on_enable": args.managed,
                    }
        if mcp_config and mcp_config.vault_token:
            mcp_kwargs["vault"] = WindowsVault()
        mcp = Service(Tools(storage, vision=vision), lambda: scope, **mcp_kwargs) if scope else None
    except ValueError:
        raise SystemExit("Invalid service configuration. See serve --help.") from None
    capture_kwargs.update(
        game_mode_enabled=capture_config.game_mode_enabled,
        game_mode_apps=capture_config.game_mode_apps,
        storage_policy=storage_policy,
    )
    with LocalServer(storage, capture_factory=capture_factory, mcp=mcp, origins=args.desktop_origin,
                     mcp_config=mcp_config, service_config_path=service_config_path,
                     capture_config=capture_config, display_enumerator=display_enumerator,
                     privacy_config=privacy_config, storage_policy=storage_policy) as server:
        server.start_retention()
        if mcp is not None:
            tools = getattr(mcp, "tools", None)
            if tools is not None and hasattr(tools, "personal_terms"):
                tools.personal_terms = (
                    server.privacy.personal_terms
                    if server.privacy.config.personal_terms_enabled else ()
                )
        effective_mcp_config = server.mcp_config if server.mcp_config is not None else mcp_config
        if args.managed and mcp is not None and effective_mcp_config is not None and effective_mcp_config.enabled:
            try:
                if mcp.agents is not None:
                    legacy = not effective_mcp_config.agent_mode
                    mcp.agents.migrate(scope, enabled=legacy)
                    if legacy and not mcp.token_configured() and not any(
                            row["agent_id"] != "legacy-default" for row in mcp.agents.list()):
                        raise RuntimeError("missing_token")
                mcp.set_enabled(True)
            except (PermissionError, RuntimeError, OSError) as error:
                server.mcp_restore_error = _mcp_restore_error_code(error)
        if args.managed and capture_factory is not None and server.capture_config.enabled:
            try:
                server.restore_capture()
            except Exception as error:
                server.capture_restore_error = _capture_restore_error_code(error)
        handshake = {"url": server.url, "token": server.token}
        if mcp is not None and not args.managed:
            mcp.prepare()
            handshake["mcp_url"] = mcp.url
            if mcp.token is not None:
                handshake["mcp_token"] = mcp.token
        print(json.dumps(handshake), flush=True)
        try:
            if args.managed:
                def close_on_eof():
                    while sys.stdin.buffer.read(4096):
                        pass
                    server.shutdown()

                Thread(target=close_on_eof, daemon=True).start()
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
