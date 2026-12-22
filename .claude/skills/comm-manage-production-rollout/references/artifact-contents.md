# Verify packaged resources before release

Use the project contract and release changes to identify required resources and their runtime paths independently of the build's file list.

In CI inspect those paths in the finished artifact after building. Verify expected content or behavior for changed resources. For generated files use the project's agreed verification of the generated result. Report missing or stale resources and block promotion even when the build completed.

Record the immutable identifier of the artifact that passed. Promote that artifact. Repeat the gate after every rebuild. Exercise omission, stale content and successful promotion of the exact checked artifact.

## Execution in a restricted runtime

Derive the package inventory and entry points from the release contract. Record permitted imports, globals, permissions and filesystem roots. From the finished artifact, load the full graph used by affected entry points in a clean context limited to that contract. Include lazy imports reached in the scenarios. Stub only necessary platform boundaries such as the SDK. Use each affected ordinary entry point, including scheduled handlers, and assert results or effects.

| Package scenario | Expected observation |
| --- | --- |
| Valid artifact | Event handler returns the expected response. Scheduled handler consumes the prepared item and performs the expected SDK operation. |
| A dependency imports a forbidden runtime module | Check reports the import and its caller and rejects the artifact. |
| A required module was omitted | Check reports the missing packaged path and blocks promotion. |
| Handler loads but writes the wrong SDK value | Load succeeds and the scenario fails at the effect assertion. |

Record separate results for the exact artifact: local with SDK stubs, live external API integration, and target platform acceptance. Mark unobserved platform triggers, permissions, queues and storage pending. When verifying ordinary startup and behavior in the target installation, use comm-verify-application-startup.
