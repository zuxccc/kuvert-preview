# Candidate crypto redistribution notices

These notices are for the proposed source candidate only, not approval to distribute an existing wheel.

- WRAPPER.txt: exact sqlcipher3 0.6.5 source distribution LICENSE (zlib-style).
- SQLCIPHER.txt: exact license block from its hash-pinned SQLCipher amalgamation (BSD3).
- SQLITE.txt: SQLite public-domain status and canonical reference.
- OPENSSL.txt: exact OpenSSL3.5.9 source LICENSE.txt (Apache2.0 and included notices).
- MODIFICATIONS.txt: local source/build changes, explicitly distinguished from upstream.

The source preparation script embeds these notices into the candidate Python package. Before distribution, verify the built wheel and frozen payload contain them and expose attribution through accessible application materials. Python, Microsoft runtime and all other Desktop dependencies retain their own separate license obligations. No production installer was generated in this stage.
