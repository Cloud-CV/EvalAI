"""Credential-free Python interpreter for one challenge. No Django imports."""

import importlib
import json
import os
import site
import socket
import sys
import traceback
from array import array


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


def _redirect_output(connection):
    """Receive two fresh write ends from the coordinator for this call."""
    handles = array("i")
    marker, ancillary, _, _ = connection.recvmsg(
        1, socket.CMSG_SPACE(2 * handles.itemsize)
    )
    if not marker:
        return False
    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            handles.frombytes(data)
    if len(handles) != 2:
        raise ConnectionError("Missing evaluator output descriptors")
    for destination, handle in enumerate(handles, start=1):
        os.dup2(handle, destination)
        os.close(handle)
    return True


def main():
    fd, compute_dir, module_name = sys.argv[1:]
    sys.argv = [module_name]
    # The package may install dependencies in its own user site at import.
    # Include that directory even when it did not exist at interpreter startup.
    sys.path[:0] = [compute_dir, site.getusersitepackages()]
    with socket.socket(fileno=int(fd)) as connection:
        connection.set_inheritable(False)
        with connection.makefile("rwb") as channel:
            if not _redirect_output(connection):
                return
            try:
                module = importlib.import_module(module_name)
            except BaseException:
                _reply(channel, error=traceback.format_exc())
                return
            _reply(channel, result=None)
            # Requests are strictly sequential. Read the next pair of
            # descriptors before the JSON request, never after scoring starts.
            while _redirect_output(connection):
                try:
                    args = json.loads(channel.readline())
                    result = module.evaluate(
                        *args["args"], submission_metadata=args["metadata"]
                    )
                    # A remote handoff is complete once dispatch returns.
                    # Never serialize an unused (potentially huge) result.
                    if args["acknowledge_only"]:
                        result = None
                    _reply(channel, result=result)
                except BaseException:
                    _reply(channel, error=traceback.format_exc())


if __name__ == "__main__":
    main()
