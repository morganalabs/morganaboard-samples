"""A fake command line agent. The user message comes from argv[2] (mode arg) or stdin (mode stdin).

`boom` exits 3; `slow` sleeps.
"""

import sys
import time

last_user_message = sys.argv[2] if sys.argv[1] == "arg" else sys.stdin.read()
if last_user_message == "boom":
    sys.exit(3)
if last_user_message == "slow":
    time.sleep(30)
sys.stdout.write("echo: " + last_user_message + "\n")
