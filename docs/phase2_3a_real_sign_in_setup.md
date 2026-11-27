# Phase 2.3A — Real sign-in setup (Worker Firebase OTP, Management Entra)

Everything below is done by the project owner in the Firebase/Google Cloud
consoles, the Microsoft Entra admin centre and local machines. No value is
filled in here and none should be pasted into chat, tickets or commits.

Worker App Android id (Phase 2.3A): **`com.ecohomely.ecohomely_worker`**
(Customer App: `com.ecohomely.ecohomely_customer`; Firebase project
`ecohomely-dev`). iOS/macOS/Linux bundle ids are still template values and
are out of scope until those platforms are targeted.

## Part 1 — Worker Firebase Phone OTP

### 1. Confirm the package id is available
- Firebase: Project settings → Your apps. No Android app with
  `com.ecohomely.ecohomely_worker` existed at the time of the Phase 2.3A
  read-only check.
- Google Play (only if the app will be published): in Play Console, *Create
  app* reserves the id on first upload. An id taken by another developer is
  rejected at that point. Do this before any public build if Play is planned.

### 2. Register the Worker Android app in `ecohomely-dev`
Console: Project settings → Your apps → Add app → Android, package name
`com.ecohomely.ecohomely_worker`, nickname e.g. `ecohomely_worker (android)`.
Or, locally:
```
firebase apps:create android "ecohomely_worker (android)" \
  --package-name com.ecohomely.ecohomely_worker --project ecohomely-dev
```
Skip "download google-services.json → add to project": the Worker App reads
its options from dart-defines (step 7), not from that file.

### 3. Obtain the Firebase configuration values
Project settings → Your apps → the worker Android app shows:
- **App ID** (`1:<sender id>:android:<…>`) → `ECOHOMELY_FIREBASE_APP_ID`
- **Project ID** (`ecohomely-dev`) → `ECOHOMELY_FIREBASE_PROJECT_ID`
- **Project number** (= sender id) → `ECOHOMELY_FIREBASE_MESSAGING_SENDER_ID`
- **Web/Android API key** (`current_key` in the app's `google-services.json`,
  or Credentials in Google Cloud) → `ECOHOMELY_FIREBASE_API_KEY`

Keep them in a local file outside source control (step 7).

### 4. Register the debug SHA-1 and SHA-256
```
keytool -list -v -keystore "%USERPROFILE%\.android\debug.keystore" \
  -alias androiddebugkey -storepass android -keypass android
```
(The debug keystore's password is the public Android default.) Add both
fingerprints to the worker app (Project settings → the app → Add fingerprint),
or `firebase apps:android:sha:create <worker app id> <sha> --project ecohomely-dev`.
Every developer machine that runs debug builds has its own debug key and needs
its fingerprints added.

### 5. Create a release keystore outside source control
```
keytool -genkeypair -v -keystore <path outside the repo>\ecohomely-worker-upload.jks \
  -alias ecohomely-worker -keyalg RSA -keysize 2048 -validity 10000
```
- Store the keystore and its passwords in a password manager / secret store;
  back them up — a lost upload key cannot be recovered locally.
- Never place the keystore or passwords in the repo, `.env`, CI logs or chat.
- The Worker App's `build.gradle.kts` still signs release builds with the
  debug key. Wiring a release `signingConfig` (reading a git-ignored
  `key.properties` or CI secrets) is a code change that needs approval.

### 6. Register the release SHA-1 and SHA-256
```
keytool -list -v -keystore <path>\ecohomely-worker-upload.jks -alias ecohomely-worker
```
Add both fingerprints to the worker app in Firebase. If the app is distributed
through Google Play with Play App Signing, also add the **app signing key**
fingerprints from Play Console → Setup → App integrity (Play re-signs the app,
so the installed app presents that key, not the upload key).

### 7. Configure the Flutter dart-defines
Create a JSON file **outside the repo**, e.g. `%USERPROFILE%\.ecohomely\worker-firebase.json`:
```json
{
  "ECOHOMELY_DATA_SOURCE": "remote",
  "ECOHOMELY_API_BASE_URL": "<backend origin reachable from the device>",
  "ECOHOMELY_AUTH": "firebase",
  "ECOHOMELY_FIREBASE_API_KEY": "<from step 3>",
  "ECOHOMELY_FIREBASE_APP_ID": "<from step 3>",
  "ECOHOMELY_FIREBASE_PROJECT_ID": "ecohomely-dev",
  "ECOHOMELY_FIREBASE_MESSAGING_SENDER_ID": "<from step 3>"
}
```
Run with `flutter run --dart-define-from-file=<that file>` (or `flutter build apk …`).
The app refuses to start if Firebase is chosen without remote mode, with
`ECOHOMELY_DEV_DECISIONS`, or with any option missing; a release build with
remote mode must use Firebase. `ECOHOMELY_DEV_TOKEN` is ignored in Firebase
mode; leave it unset.

### 8. Backend settings
```
WORKER_AUTH_PROVIDER=firebase
WORKER_FIREBASE_PROJECT_ID=ecohomely-dev
```
The backend refuses to start with `firebase` and no project id. The backend
verifies Firebase ID tokens with Google's public keys; no service-account key
is needed for that.

### 9. Restrict the Android API key
Google Cloud console (project `ecohomely-dev`) → APIs & Services → Credentials:
- Firebase usually creates **one** "Android key (auto created by Firebase)"
  shared by every Android app in the project. Check which key the worker app's
  config uses; if it is shared with the Customer App, the restriction must
  list **both** apps or the Customer App breaks.
- Application restrictions → Android apps → add
  `com.ecohomely.ecohomely_worker` with each registered SHA-1 (debug, release,
  Play app signing), keeping the customer entries.
- API restrictions → restrict to the APIs Firebase Auth needs (at least
  Identity Toolkit API and Token Service API; Firebase Installations API if
  other Firebase SDKs are added). Both apps currently use only
  `firebase_core` and `firebase_auth`. Re-test **both** the Customer App and
  the Worker App sign-in after each change.
- Optionally enable the Play Integrity API for app verification; otherwise the
  SDK falls back to a reCAPTCHA browser check.
- Check Authentication → Settings → SMS region policy allows India (+91) and
  that the project's SMS quota/plan covers real messages.

### 10. Real OTP test
Pre-reqs: steps 2–4, 7, 8 done; backend running with the worker provider set
and reachable from the device; one worker record exists.
1. Optional first pass with a Firebase **test phone number** (Authentication →
   Sign-in method → Phone → test numbers): no SMS is sent, the fixed code is
   entered manually.
2. Install the debug build on a real device (or Play-services emulator), enter
   the phone number, receive and enter the code.
3. Expect the message "This sign-in is not linked to a worker account yet.
   Please contact Operations." (backend 403 `{"reason": "worker_not_linked"}`).
   The app then signs the Firebase session out, but Firebase has already
   created the user.
4. Find the user in Firebase Authentication → Users, confirm the person, copy
   the UID; in the Management App open Workforce → Sign-in Links (Operations
   role only), look up the worker id and link the UID.
5. Sign in again with a fresh code → the worker's jobs load.
6. Negative checks: wrong code; resend; change number; unlink the UID → the
   next backend request is refused (the link is checked on every request);
   linking the same UID to a second worker → 409 `identity_in_use`; linking a
   second UID to an already linked worker → 409 `worker_already_linked`.
Record the result as a real-provider test only once these steps pass.

## Part 2 — Management Microsoft Entra ID

### API registration (the backend)
- Entra admin centre → App registrations → New: e.g. `ECOHOMELY API`,
  **single tenant** (the backend refuses tokens whose `tid` differs).
- **Access token version 2**: in the app's Manifest set
  `"requestedAccessTokenVersion": 2` (older manifest editor:
  `"accessTokenAcceptedVersion": 2`). The backend requires `ver == "2.0"` and
  issuer `https://login.microsoftonline.com/<tenant id>/v2.0`; v1 tokens are refused.
- Expose an API → set the Application ID URI (default `api://<API client id>`)
  → Add a scope, e.g. `access_as_user`, *Admins and users*, enabled.
- No client secret, certificate or app roles are needed (roles in tokens are
  ignored; grants come from the backend).

### SPA registration (the Management App)
- New registration, e.g. `ECOHOMELY Management`, single tenant.
- Authentication → Add a platform → **Single-page application** → redirect
  URI = the Management App origin exactly (scheme, host, port; e.g. the dev
  server origin and the production origin). The app signs in with a popup and
  uses `VITE_ENTRA_REDIRECT_URI` or, if unset, `window.location.origin`.
- API permissions → Add → My APIs → `ECOHOMELY API` → Delegated → the scope →
  Grant admin consent.
- No client secret (public client, PKCE).

### Values that must agree
| Setting | Value |
|---|---|
| Backend `ENTRA_TENANT_ID` = admin `VITE_ENTRA_TENANT_ID` | Directory (tenant) id GUID, as the portal shows it (the backend compares it exactly with `tid` and builds the expected issuer from it) |
| Backend `ENTRA_API_AUDIENCE` | **API registration's Application (client) id** — the `aud` of v2.0 access tokens (not the `api://` URI) |
| Backend `ENTRA_REQUIRED_SCOPE` | the bare scope name, e.g. `access_as_user` (matched against the token's `scp`) |
| Admin `VITE_ENTRA_API_SCOPE` | the full delegated scope the browser requests: `<Application ID URI>/<scope name>` (with the default URI: `api://<API client id>/<scope name>`). The app refuses a value without `/` |
| Admin `VITE_ENTRA_CLIENT_ID` | **SPA** registration's Application (client) id |
| Admin `VITE_ENTRA_REDIRECT_URI` (optional) | one of the SPA redirect URIs, exactly |

### Environment variables
Backend:
```
STAFF_AUTH_PROVIDER=entra
ENTRA_TENANT_ID=…
ENTRA_API_AUDIENCE=…
ENTRA_REQUIRED_SCOPE=…
```
Management App (build-time; rebuild after changes):
```
VITE_STAFF_AUTH=entra
VITE_ENTRA_TENANT_ID=…
VITE_ENTRA_CLIENT_ID=…
VITE_ENTRA_API_SCOPE=…
VITE_ENTRA_REDIRECT_URI=…   # optional
```
None of these is a secret, but keep them in the deployment's environment, not
the repo.

### Staff identity and role grants
1. An Entra administrator looks up each staff member's **Object ID**
   (Entra admin centre → Users → the user → Object ID) and confirms the
   person. The tenant id is the same Directory (tenant) id as above.
2. On the backend host, against the target database:
   ```
   python -m app.staff.cli grant --tenant <tenant id> --object-id <oid> \
     --name "<display name>" --by "<who approved>" --role operations
   python -m app.staff.cli grant … --role quality_reviewer
   python -m app.staff.cli list
   ```
   `revoke` takes `--tenant`, `--object-id` and `--role`; `deactivate` and
   `activate` take `--tenant` and `--object-id`. Grant only the roles each
   person needs: `operations` and `quality_reviewer` are separate and neither
   implies the other.
3. A valid Entra token for someone with no staff record, or an inactive one,
   is refused on every staff route including `/staff/me` (403). An active
   member's `/staff/me` returns their granted roles, which the Management App
   uses for navigation; each operations route needs the `operations` grant and
   each quality route the `quality_reviewer` grant (403 otherwise). The backend
   authorises every request regardless of the UI.

### Real Entra test
1. User with `operations` only: sign in → `/staff/me` lists `operations` →
   Sign-in Links and dispatch pages work → Quality Reviews refused.
2. User with `quality_reviewer` only: Quality Reviews work → operations routes 403.
3. User with no staff record: signed in at Entra, refused by the backend (403).
   Deactivated member: same.
4. Sign-out ends the Microsoft session in a popup; tokens are only ever cached in memory, so a reload also drops them.
