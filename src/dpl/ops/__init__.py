"""dpl.ops — application-operating modules: operations ON DPL, BY DPL code.

Qualification rule (J-045 / BR R-010): a script that imports application
code belongs INSIDE dpl; a script operating on the repository/toolchain
stays in scripts/. Sub-packages: operational/ (recurring maintenance),
one_time/ (single-use utilities). Future preflight/health land here.
"""
