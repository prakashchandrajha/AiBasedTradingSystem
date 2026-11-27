"""Static analysis: what the project defines, what it calls, and what a change can reach.

This package is what makes gittool know the *architecture* rather than only the
handful of functions an agent remembered to name. Everything here is pure AST
work: no imports of the target project, no execution, so it is safe to run on
any tree, any OS, at near-zero cost.
"""
