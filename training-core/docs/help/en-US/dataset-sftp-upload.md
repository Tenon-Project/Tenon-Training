# Dataset SFTP Upload

Datasets can be uploaded directly with a standard SFTP client such as FileZilla, WinSCP, or the `sftp` command. No additional tooling is required.

## Steps

1. Open the dataset upload dialog, choose **SFTP**, enter a version, and click **Generate SFTP Connection**.
2. The dialog shows a temporary account:
   - Host
   - Port (default 2022)
   - Temporary username
   - Temporary password (masked by default; use the eye button to reveal)
3. Create a new SFTP connection in FileZilla or WinSCP with these details.
4. Drag dataset files or folders into the root directory. The root maps to the storage prefix for this version only.
5. Return to the dialog and click **Confirm Upload**. The system verifies each file and creates the version while showing progress.

## Notes

- Temporary credentials expire after 30 minutes. Click **Refresh credentials** to reissue them; uploaded files are preserved.
- Up to 1 GiB per file and 50000 files per upload.
- The SFTP account can only see the current dataset version prefix; it cannot download or delete other versions.
- Wait for the version-created confirmation before closing the dialog.
- If the page reports that object storage or the SFTP service is unavailable, ask an administrator to check S3 and SFTPGo status.
