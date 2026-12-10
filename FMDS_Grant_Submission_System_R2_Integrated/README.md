# FMDS Grant Submission System

Prototype for electronic submission and tracking of UPOU Research and Dissemination Grant (RDG) and University Research Grant (URG) applications.

## Important: account and database persistence

New accounts are saved in the database when registration succeeds. Passwords are stored as hashes, not plain text. The application uses SQLite by default at `instance/grant_system.db` when running locally.

**If hosted online:** do not rely on the default local SQLite file unless the host provides persistent storage. A redeploy or restart on an ephemeral filesystem can make accounts and application records appear to disappear.

Recommended production setup:

1. Use a managed PostgreSQL database and set the `DATABASE_URL` environment variable to its connection URL. The application accepts both `postgres://` and `postgresql://` formats.
2. Set a strong random `SECRET_KEY` environment variable.
3. Keep uploaded files on persistent object/file storage as well. The current `uploads` directory is local to the application and may also be ephemeral on a host.

Alternative for a host with a persistent disk: mount the disk and set `SQLITE_DB_PATH` to a file on that disk (for example, `/var/data/grant_system.db` if the disk is mounted at `/var/data`). Do not point it to the temporary application directory.

## Run locally on Windows

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
flask --app app init-db
flask --app app create-admin
flask --app app run --debug
```

`init-db` creates missing tables and does not delete records. `create-admin` creates the first administrator only. It refuses to create another administrator if one already exists. Use the `/users` page while signed in as an administrator to manage staff roles.

## Safe database reset (SQLite development database only)

**Back up the project folder and verify the active database location before resetting.** The reset command is destructive to the selected SQLite database, but first creates a timestamped, consistent backup beside it. It requires both a command-line confirmation flag and typing the exact confirmation phrase.

```powershell
flask --app app reset-db --confirm
```

This command refuses to reset PostgreSQL. For official publication, the safer approach is to provision a **new, empty production database** and set `DATABASE_URL` to that new database before running `init-db` and `create-admin`. Do not point the production deployment at the old database if you want a clean start. Keep the old database as a backup until the new deployment has been verified.

The reset command does not delete uploaded documents in the `uploads` folder. Preserve and review that folder separately; do not delete it until you have confirmed that all needed files are backed up and the fresh deployment is using a clean upload-storage location.

## Render deployment notes

- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn app:app`
- Set `DATABASE_URL` to the PostgreSQL connection string from your database provider.
- Set `SECRET_KEY` to a long, random value.
- Ensure the database tables have been initialized once with `flask --app app init-db` against the production database.
- Back up the existing SQLite database before moving to PostgreSQL. Existing SQLite accounts are not automatically copied into PostgreSQL by changing `DATABASE_URL`.

## Existing database

The ZIP may include `instance/grant_system.db` from the development environment. Keep a separate backup before changing database settings or deploying. The `.gitignore` intentionally excludes `instance/` so private/local database files are not accidentally committed to a public repository.

## Notes

This is an academic prototype. Confirm current institutional policies and workflow requirements with FMDS before using it for actual applications. Do not upload confidential applicant information to an unapproved deployment.


## Applicant resubmission workflow

When an administrator returns an application as incomplete, the applicant receives an in-app notification and the status becomes `Incomplete - Applicant Action Required`. The applicant can open the application, upload one or more revised/additional PDF, DOC, DOCX, or ODT files, and resubmit them. Applications returned for committee revisions use the same upload flow.

Each resubmission changes the eligibility status back to `Pending` and the application status to `Revision Submitted`, reopening the administrator review controls. Earlier uploaded files, screening rows, decisions, and activity entries are retained as history; revised files are added as new document records rather than overwriting earlier uploads.

## Important Render storage note

The default SQLite database path is inside the application's `instance` directory. That path is suitable for local development, but Render Free web services have ephemeral filesystems. A redeploy/restart may therefore lose changes written to the local SQLite database. For persistent production records, use a persistent storage option or a managed database and migrate existing records before switching. Do not delete the existing database during migration.


## Persistent applicant document storage with Cloudflare R2

For Render Free, configure a **private Cloudflare R2 bucket** for uploaded documents. R2 is accessed through its S3-compatible API using `boto3`. When all R2 variables are configured, new application uploads and applicant revision uploads go to R2; protected document downloads are streamed through the Flask route after the existing application-access check. The bucket itself should remain private. Do not enable public bucket access.

### 1. Create the R2 bucket and API credentials

1. In Cloudflare, open **R2 Object Storage** and create a bucket dedicated to this application.
2. Keep public access disabled.
3. Create an R2 API token with **Object Read & Write** permission scoped only to this bucket.
4. Copy the Account ID, Access Key ID, Secret Access Key, and S3 endpoint. The endpoint format is `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`.
5. Keep the secret key private. Never put it in source code, GitHub, screenshots, or this README.

Cloudflare's official setup guide: https://developers.cloudflare.com/r2/get-started/s3/
Cloudflare's boto3 guide: https://developers.cloudflare.com/r2/examples/aws/boto3/

### 2. Configure Render environment variables

In the Render web service, open **Environment** and add these variables:

- `R2_ACCOUNT_ID` = your Cloudflare account ID
- `R2_ACCESS_KEY_ID` = your R2 Access Key ID
- `R2_SECRET_ACCESS_KEY` = your R2 Secret Access Key
- `R2_BUCKET_NAME` = your exact bucket name

Do not add quotation marks around the values. Do not share the secret values in chat. Redeploy after saving the environment variables.

### 3. Verify the connection

After configuring the variables, run this command in the Render Shell (if available) or locally with the same environment variables:

```powershell
flask --app app check-r2
```

A successful check confirms the application can reach the bucket. It does not replace a real upload/download test.

### 4. Local development

Leave the four R2 variables unset to continue saving files in the local `uploads` folder. When all four variables are set, the app uses R2. If only some are set, the app stops with a configuration error rather than silently falling back to local storage.

### Important migration note

This integration sends **new uploads** to R2. Existing files already saved in a local `uploads` folder are not automatically copied. Before switching an existing live system, back up the database and uploads folder, copy every existing stored file to R2 using its exact `stored_name` as the object key, and verify downloads before retiring the old files. The database's `Document.stored_name` values remain unchanged.

### Security and production note

- Keep the R2 bucket private; downloads go through the authenticated Flask route.
- Use a bucket-scoped token with only the permissions this app needs.
- Do not log credentials or generate permanent public document URLs.
- Configure backups/retention and test restore procedures.
- Before storing real applicant information, obtain institutional approval for the hosting and data-processing arrangement and confirm applicable privacy/security requirements.
