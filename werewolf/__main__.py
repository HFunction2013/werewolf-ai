import sys

# `python -m werewolf host ...` runs the interactive console host;
# everything else runs the stdio MCP server as before.
if len(sys.argv) > 1 and sys.argv[1] == "host":
    from .host import main as host_main

    sys.exit(host_main(sys.argv[2:]))

from .server import main

if __name__ == "__main__":
    main()
