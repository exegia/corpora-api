"""Launch the isolated Doc4CF executable with resource ceilings on POSIX hosts."""

import os
import resource
import sys


def main() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (55, 60))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16_000_000, 16_000_000))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (1_500_000_000, 1_500_000_000))
    os.execv(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
