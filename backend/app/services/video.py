from datetime import datetime
import os
import shutil
import uuid

from sqlalchemy.orm import Session, selectinload
from typing import BinaryIO, Dict, List, Optional, cast

from app.core.config import settings
from app.core.context import ServiceContext
from app.core.exceptions import ForbiddenError, ProcessingError, VideoNotFoundError
from app.database.models import Assignment, ProjectVideo, Video
from app.services.gcs import GCSService
# from app.services.preprocess import PreprocessService


class VideoService:
    def __init__(self, db: Session, ctx: ServiceContext, gcs_service: GCSService) -> None:
        self.db = db
        self.ctx = ctx
        self.gcs_service = gcs_service or GCSService()
        self.preprocess_service = None
    
    def _upload_single_video(self, file_path: str, label: Optional[str], description: Optional[str]) -> Video:
        id, gcp_path = self.gcs_service.upload_video(file_path)
        new_video_label = label or os.path.splitext(os.path.basename(file_path))[0]
        new_video = Video(id=id, src=gcp_path, label=new_video_label, description=description)
        self.db.add(new_video)
        self.db.commit()
        self.db.refresh(new_video)
        return new_video

    def _upload_multiple_videos(self, file_path_list: list[str], label: Optional[str], description: Optional[str]) -> list[Video]:
        uploaded_videos: list[Video] = []
        try:
            for idx, file_path in enumerate(file_path_list):
                id, gcp_path = self.gcs_service.upload_video(file_path)
                new_video_label = f"{label} {idx+1}" if label else os.path.splitext(os.path.basename(file_path))[0]
                new_video = Video(id=id, src=gcp_path, label=new_video_label, description=description)
                self.db.add(new_video)
                uploaded_videos.append(new_video)
            self.db.commit()
            for v in uploaded_videos:
                self.db.refresh(v)
            return uploaded_videos
        except Exception:
            self.db.rollback()
            raise ProcessingError("Failed to upload videos. Transaction rolled back.")

    def _cleanup_files(self, file_path_list: list[str]) -> None:
        for file_path in file_path_list:
            if os.path.exists(file_path):
                os.remove(file_path)

    def _require_admin(self) -> None:
        """Verify user is an admin."""
        if not self.ctx.is_admin:
            raise ForbiddenError("Admin privileges required to access this resource")

    def list_all(self) -> List[Dict[str, str | int | datetime]]:
        self._require_admin()
        videos = (self.db.query(Video).options(selectinload(Video.project_links))).all()
        video_list = []
        for video in videos:
            project_links = getattr(video, "project_links", [])
            video_list.append({
                "id": cast(str, video.id),
                "src": cast(str, video.src),
                "label": cast(str, video.label),
                "description": cast(str, video.description),
                "linkCount": len(project_links),
                "createdAt": cast(datetime, (video.created_at))
            })
        return video_list

    def _require_assigned(self, video_id: str) -> None:
        """Verify the user is an admin or has an assignment for this video."""
        if self.ctx.is_admin:
            return
        assigned = (
            self.db.query(Assignment.id)
            .join(ProjectVideo, Assignment.project_video_id == ProjectVideo.id)
            .filter(
                ProjectVideo.video_id == video_id,
                Assignment.user_id == self.ctx.user_id,
            )
            .first()
        )
        if not assigned:
            raise ForbiddenError("You are not assigned to this video")

    def get(self, video_id: str) -> Video:
        self._require_admin()
        video = self.db.query(Video).filter(Video.id == video_id).first()
        if not video:
            raise VideoNotFoundError(video_id)
        return video

    def delete(self, video_id: str) -> None:
        self._require_admin()

        video = self.db.query(Video).options(selectinload(Video.project_links)).filter(Video.id == video_id).first()
        if not video:
            raise VideoNotFoundError(video_id)
        
        if getattr(video, "project_links", []):
            raise ForbiddenError("Cannot delete video that is linked to a project. Unlink from all projects before deletion.")
        self.gcs_service.delete_video(str(video.src))
        self.db.delete(video)
        self.db.commit()

    def get_signed_url(self, video_id: str) -> str:
        self._require_assigned(video_id)
        video = self.db.query(Video).filter(Video.id == video_id).first()
        if not video:
            raise VideoNotFoundError(video_id)
        return self.gcs_service.generate_signed_url(str(video.src))
    
    def get_upload_signed_url(self, filename: Optional[str] = None, content_type: Optional[str] = None) -> tuple[str, str, str]:
        self._require_admin()
        video_id = str(uuid.uuid4())
        ext = ".mp4"
        if filename and "." in filename:
            ext = os.path.splitext(filename)[1]
        blob_name = f"videos/{video_id}{ext}"
        upload_url = self.gcs_service.generate_upload_signed_url(blob_name, content_type=content_type)
        return video_id, blob_name, upload_url

    def create(self, video_id: str, src: str, label: str, description: Optional[str] = None) -> Video:
        self._require_admin()
        new_video = Video(id=video_id, src=src, label=label, description=description)
        self.db.add(new_video)
        self.db.commit()
        self.db.refresh(new_video)
        return new_video

    def upload_video(self, file_path: str, label: Optional[str], description: Optional[str] = None) -> list[Video]:
        self._require_admin()

        created_video = self._upload_single_video(file_path, label, description)
        self._cleanup_files([file_path])

        return [created_video]
    
    # def upload_video_with_preprocess(self, file_path: str, label: Optional[str], description: Optional[str] = None) -> list[Video]:
    #     self._require_admin()

    #     file_path_list = self.preprocess_service.process_video(file_path, settings.OUTPUT_PATH)
    #     created_videos: list[Video] = self._upload_multiple_videos(file_path_list, label, description)
    #     self._cleanup_files(file_path_list + [file_path])

    #     return created_videos

    def save_upload_locally(self, file: BinaryIO, filename: str) -> str:
        safe_filename = os.path.basename(filename)
        file_location = os.path.join(settings.UPLOAD_DIRECTORY, safe_filename)
        with open(file_location, "wb") as buffer:
            shutil.copyfileobj(file, buffer)
        return file_location
