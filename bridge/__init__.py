import os
import ssl
import sys


def use_system_ca_file(platform=sys.platform, ca_file="/etc/ssl/cert.pem"):
    # The Mac build looks for root certificates in a folder of the build machine.
    if platform != "darwin" or os.environ.get("SSL_CERT_FILE"):
        return
    if ssl.get_default_verify_paths().cafile is None and os.path.isfile(ca_file):
        os.environ["SSL_CERT_FILE"] = ca_file


use_system_ca_file()
