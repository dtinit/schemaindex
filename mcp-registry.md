
## Publishing in MCP Registry

For the http://schemas.pub instance, the MCP registry uses the metadata
in `server.json` at the root of this repository.  We will publish again only
when that metadata changes, and increase `version` each time.  We prove that
we own the `pub.schemas` namespace with a public key in a TXT record on the
root of `schemas.pub` (see [DNS authentication](https://modelcontextprotocol.io/registry/authentication#dns-authentication) for how to create or
replace the key).

To publish from the root of this repository:

```sh
brew install mcp-publisher
mcp-publisher login dns --domain schemas.pub --private-key "<hex-encoded private key>"
mcp-publisher publish
```

Then check that the [registry listing](https://registry.modelcontextprotocol.io/v0.1/servers?search=pub.schemas) shows the new version.