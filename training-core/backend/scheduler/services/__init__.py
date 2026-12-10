"""Scheduler service package.

Scheduler services (allocator, dispatcher, settle worker, gang coordinator,
inventory refresh, etc.) live in dedicated submodules. Kept as a package so test
imports of ``plugins.training-scheduler.backend.services`` succeed.
"""
