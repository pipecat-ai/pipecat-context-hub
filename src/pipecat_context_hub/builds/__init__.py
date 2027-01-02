"""Versioned builds of the index for a shared hub: one for each Pipecat release, and head.

``refresh`` keeps one index that follows its sources. A build here is made once, in empty
Postgres tables, from a lock that names one commit for every source, and never changes after
it is published. The plan is docs/dev_plans/20261228-feature-versioned-builds.md.
"""
