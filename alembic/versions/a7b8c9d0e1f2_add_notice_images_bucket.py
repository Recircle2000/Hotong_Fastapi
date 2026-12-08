"""Add the public notice-images bucket for images in notice bodies.

Revision ID: a7b8c9d0e1f2
Revises: f3a4b5c6d7e8
Create Date: 2026-12-09 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op


revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, None] = "f3a4b5c6d7e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    # 공지 본문 이미지용 공개 버킷. 공지 조회 API가 인증 없이 열려 있어 이미지도 공개로 둔다.
    # 업로드·삭제는 서버가 서비스 롤 키로만 하므로 storage.objects에 정책을 추가하지 않는다.
    # 크기·형식 제한은 서버 검사(services/notice_image.py)와 같은 값으로 한 번 더 건다.
    op.execute(
        """
        insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
        values (
            'notice-images',
            'notice-images',
            true,
            5242880,
            array['image/jpeg', 'image/png', 'image/webp', 'image/gif']
        )
        on conflict (id) do update
        set public = excluded.public,
            file_size_limit = excluded.file_size_limit,
            allowed_mime_types = excluded.allowed_mime_types
        """
    )


def downgrade() -> None:
    # 버킷 안의 이미지는 게시된 공지 본문이 가리키고 있을 수 있어 버킷은 지우지 않는다.
    pass
