"""Tool adapters. Swap mocks for real integrations without touching agents."""

from .base import ToolBundle
from .mock import MockToolBundle, build_demo_bundle

__all__ = ["ToolBundle", "MockToolBundle", "build_demo_bundle"]
