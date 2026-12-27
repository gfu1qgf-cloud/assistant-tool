# Promote the reviewed Windows package

The merge base for release promotion is a release-only descendant of the tested build recorded in
`packaging/reviewed-release.json`. Keep the main history; do not force-push or build a different
archive just because the release commit has a different SHA.

1. Finish the source/attribution review and record version-matched evidence. Static preflight
   without an archive still refuses to authorize a new build.
   Keep the tested runtime bytes. Replace QA-only metadata and the QA notice ZIP with the final
   notices as `ThirdPartyQt/Qt-6.12.1-WebEngine-6.140.0-Notices.zip`, include its README, and update
   the changelog and notices. Use `packaging/stage_reviewed_release.py` with the pinned QA ZIP and
   final notices ZIP. Take the SHA-256 of the resulting formal ZIP.
2. Before upload, from a clean checkout of the exact intended release commit, run the verifier:

   ```powershell
   $env:ASSISTANTTOOL_VERIFIED_MEDIA = '1'
   $target = git rev-parse HEAD
   python -B packaging/verify_reviewed_release.py 'path/to/AssistantTool-Windows.zip' --sha256 '<approved-final-sha256>' --release-commit $target
   ```

   The optional `--qa` mode proves continuity of an internal package, not approval to publish.
   The payload digest excludes only named distribution documents; changes to runtime resources,
   binaries or build inputs require a new reviewed candidate.
3. After explicit authorization to stage the final program, select the unpublished GitHub draft
   whose version and target are the exact release version and commit. Verify the staged
   `AssistantTool-Windows.zip` by running **Verify Reviewed Release** with the draft ID, asset ID
   and the approved final ZIP SHA. The workflow verifies that all five exact corresponding source
   archives are also present in that same draft. It only reads and verifies; it cannot create a tag
   or publish. If the workflow token cannot read the draft, keep the gate closed and run the same
   check on the asset downloaded by an authorized operator.
4. After publication is approved, publish that same staged draft and verify its tag and byte digest.
   CodeQL is triggered by release publication, independently of the verification workflow.
