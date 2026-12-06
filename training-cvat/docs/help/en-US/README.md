# CVAT Dataset Import

A CVAT source belongs to one training project. Enter the API token only when creating a connection or rotating its credential. A stored token cannot be viewed or filled back into a form; it can only be rotated or revoked by deleting the connection.

The workflow discovers export formats from the connected CVAT instance. YOLO detection, segmentation, pose, OBB, and COCO templates appear only when their matching format is available. The worker exports the selected Project or Task, validates the file tree, and creates an immutable DatasetVersion.

After a successful import, training uses the server-issued ConsumptionProfile. The browser cannot override the entrypoint or arguments. The original export archive exists only in controlled temporary storage; persistent storage contains content-addressed files and a manifest.

A failed import can be retried as a new snapshot. Cancellation stops later stages and cleans an uncommitted lease and candidate CAS objects. It never rewrites a completed DatasetVersion.
