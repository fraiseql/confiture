# Security Policy

## Reporting Security Vulnerabilities

**DO NOT** open public issues for security vulnerabilities.

Instead, report it privately through GitHub's private vulnerability reporting
([Report a vulnerability](https://github.com/fraiseql/confiture/security/advisories/new),
under the repository's Security tab), with:

- Description of vulnerability
- Steps to reproduce
- Potential impact
- Any known workarounds

No response time is promised.

### How fixes are released

- A fix for a privately reported issue lands on `main` as soon as it is ready and has
  passed the same gates as any other change. Its commit and pull request describe the
  behaviour change, not a step-by-step reproduction.
- The advisory is published with the next release, naming the version that contains the
  fix.
- Reproduction details and the reporter's material stay private until the advisory is
  published.

## Supported Versions

Fixes go into the next release; earlier releases are not patched. Upgrade to the latest
release to receive them.

---

**Maintained By**: the FraiseQL project (there is no dedicated security team)
