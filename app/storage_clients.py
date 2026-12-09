"""Alibaba OSS adapter. Streaming single PUT; no orphan multipart uploads."""
from pathlib import Path


class OSSClient:
    def __init__(self, config):
        import oss2
        import logging
        logging.getLogger('oss2').setLevel(logging.WARNING)
        self.bucket = oss2.Bucket(oss2.Auth(config['access_key'], config['secret_key']),
                                 config['endpoint'], config['bucket'], connect_timeout=60)
        # Account proxies must never accidentally become storage credentials' route.
        self.bucket.session.session.trust_env = False

    def validate_bucket(self):
        from app.object_storage import StorageError
        self.validate_retention()
        if self.bucket.get_bucket_acl().acl != 'public-read':
            raise StorageError('当前公开直链模式要求 Bucket 为公共读；禁止公共读写')

    def validate_retention(self):
        import oss2
        from app.object_storage import StorageError
        if self.bucket.get_bucket_versioning().status in ('Enabled', 'Suspended'):
            raise StorageError('请使用未开启过版本控制的专用 Bucket；历史版本不能按当前规则清理')
        try:
            self.bucket.get_bucket_worm()
        except oss2.exceptions.NoSuchWORMConfiguration:
            return
        raise StorageError('Bucket 存在合规保留策略，无法保证 12 小时清理')

    def put(self, key, path, mime):
        self.bucket.put_object_from_file(key, str(path), headers={
            'Content-Type': mime, 'Cache-Control': 'no-store',
            'x-oss-object-acl': 'default'})

    def head(self, key):
        return self.bucket.head_object(key).content_length

    def delete(self, key):
        self.bucket.delete_object(key)
        # A 2xx delete alone is insufficient when a policy creates delete markers.
        import oss2
        try:
            self.bucket.head_object(key)
        except oss2.exceptions.ServerError as exc:
            if exc.status == 404:
                return
            raise
        raise RuntimeError('delete_not_confirmed')

    def close(self):
        self.bucket.session.session.close()
