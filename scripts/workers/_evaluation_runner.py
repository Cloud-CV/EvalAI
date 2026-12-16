"""Credential-free Python interpreter for one challenge. No Django imports."""

import importlib
import json
import site
import socket
import sys
import traceback


def _serialize(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    # Preserve the numeric type of numpy scalar scores.
    if type(value).__module__.startswith("numpy") and hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


def _reply(channel, **message):
    payload = json.dumps(message, default=_serialize)
    sys.stdout.flush()
    sys.stderr.flush()
    channel.write(payload.encode("ascii") + b"\n")
    channel.flush()


def main():
    fd, compute_dir, module_name = sys.argv[1:]
    sys.argv = [module_name]
    # The package may install dependencies in its own user site at import.
    # Include that directory even when it did not exist at interpreter startup.
    sys.path[:0] = [compute_dir, site.getusersitepackages()]
    with socket.socket(fileno=int(fd)) as connection:
        connection.set_inheritable(False)
        with connection.makefile("rwb") as channel:
            try:
                module = importlib.import_module(module_name)
            except BaseException:
                _reply(channel, error=traceback.format_exc())
                return
            _reply(channel, result=None)
            for request in channel:
                try:
                    args = json.loads(request)
                    result = module.evaluate(
                        *args["args"], submission_metadata=args["metadata"]
                    )
                    _reply(channel, result=result)
                except BaseException:
                    _reply(channel, error=traceback.format_exc())


if __name__ == "__main__":
    main()
