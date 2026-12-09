"""Create a new mode-0600 Compose environment; never overwrite existing secrets."""
import argparse
import os
import secrets
from pathlib import Path


def create(path):
    # Hex avoids URI/interpolation ambiguity for PostgreSQL and Redis passwords.
    values = {key: secrets.token_hex(32) for key in (
        'POSTGRES_PASSWORD', 'REDIS_PASSWORD', 'ADMIN_PASSWORD',
        'SESSION_SECRET', 'SIGNUP_CREDENTIALS_KEY')}
    values.update(ADMIN_USER='admin', BIND_ADDRESS='127.0.0.1',
                  GATEWAY_PORT='8090', PUBLIC_BASE='http://127.0.0.1:8090')
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(''.join(f'{key}={value}\n' for key, value in values.items()))
    return path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('.env.deployment'))
    args = parser.parse_args()
    print(f'已生成 {create(args.output)}，请妥善保存；密钥未输出到终端。')
