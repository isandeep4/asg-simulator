"""ASG Simulator: a local model of AWS EC2 Auto Scaling Groups."""

import warnings

# urllib3 (used by the Docker SDK) warns on macOS's system Python, which is built with
# LibreSSL. The simulator only talks to the local Docker socket, so the warning is noise.
warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")

__version__ = "0.1.0"
