"""Templateo Engine 数据模型（开源版）。

只保留引擎记录模型（项目/素材/任务/版本/数据回填）；
SaaS 业务模型（用户/租户/计费/运营位/知识库）在商业版中，不随开源分发。
"""
from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (JSON, DateTime, Float, ForeignKey, Integer,
                        String, Text)
from sqlalchemy.orm import Mapped, mapped_column

from templateo_engine.database import Base


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Setting(Base):
    """引擎级 KV 配置（提供商参数等）。"""
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: _uid("prj"))
    # 可选归属标识（集成方自己的业务 ID，便于多租户集成，引擎不做鉴权）
    tenant_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    owner_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    title: Mapped[str] = mapped_column(String(200), default="未命名项目")
    brief: Mapped[str] = mapped_column(Text, default="")
    ratio: Mapped[str] = mapped_column(String(12), default="9:16")
    width: Mapped[int] = mapped_column(Integer, default=1080)
    height: Mapped[int] = mapped_column(Integer, default=1920)
    fps: Mapped[int] = mapped_column(Integer, default=25)
    storyboard: Mapped[dict] = mapped_column(JSON, default=dict)
    cover_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    output_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="draft")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class StoryboardVersion(Base):
    """分镜版本快照 —— 任意历史版本可回滚。"""
    __tablename__ = "storyboard_versions"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: _uid("ver"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    label: Mapped[str] = mapped_column(String(120), default="")
    source: Mapped[str] = mapped_column(String(24), default="manual")
    storyboard: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class Asset(Base):
    __tablename__ = "assets"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: _uid("ast"))
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    kind: Mapped[str] = mapped_column(String(12))
    filename: Mapped[str] = mapped_column(String(300))
    stored_name: Mapped[str] = mapped_column(String(300))
    url: Mapped[str] = mapped_column(String(500))
    duration: Mapped[float | None] = mapped_column(Float, nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    origin: Mapped[str] = mapped_column(String(24), default="upload")
    origin_detail: Mapped[str | None] = mapped_column(String(500), nullable=True)
    license: Mapped[str | None] = mapped_column(String(120), nullable=True)
    attribution: Mapped[str | None] = mapped_column(String(300), nullable=True)
    ai_meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class RenderJob(Base):
    __tablename__ = "render_jobs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: _uid("job"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    status: Mapped[str] = mapped_column(String(24), default="queued")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(String(300), default="")
    output_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    output_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    log: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class SubtitleJob(Base):
    """AI 字幕识别任务。"""
    __tablename__ = "subtitle_jobs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: _uid("sbj"))
    project_id: Mapped[str] = mapped_column(String(40), index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    asset_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(String(300), default="")
    engine: Mapped[str] = mapped_column(String(40), default="")
    segments: Mapped[list] = mapped_column(JSON, default=list)
    text: Mapped[str] = mapped_column(Text, default="")
    duration: Mapped[float | None] = mapped_column(Float, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class WorkflowJob(Base):
    """流水线任务（切分镜 / 粗剪 / 质检 / 增强 …）。"""
    __tablename__ = "workflow_jobs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: _uid("wfj"))
    project_id: Mapped[str] = mapped_column(String(40), index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    step: Mapped[str] = mapped_column(String(40), default="")
    status: Mapped[str] = mapped_column(String(16), default="queued")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(String(300), default="")
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class MetricReport(Base):
    """手动数据回填 —— 发布表现记录，闭环复盘用。"""
    __tablename__ = "metric_reports"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: _uid("mtr"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    platform: Mapped[str] = mapped_column(String(24), default="douyin")
    published_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    views: Mapped[int] = mapped_column(Integer, default=0)
    likes: Mapped[int] = mapped_column(Integer, default=0)
    comments: Mapped[int] = mapped_column(Integer, default=0)
    collects: Mapped[int] = mapped_column(Integer, default=0)
    shares: Mapped[int] = mapped_column(Integer, default=0)
    finish_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    conversions: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class CardUsage(Base):
    """卡片使用记录 —— 数据驱动迭代依据。"""
    __tablename__ = "card_usages"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: _uid("cus"))
    project_id: Mapped[str] = mapped_column(String(40), index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    card_type: Mapped[str] = mapped_column(String(24))
    card_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
