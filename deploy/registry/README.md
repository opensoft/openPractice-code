# Patient Registry standalone development

The `002-patient-registry` worktree starts at code `99f4f614d6283db9c4bc9d7ccd6e2a9f2dfb1a8b`. That reviewed main revision contains the staffing and adapter modules. Feature 1 adds the minimal standalone Frappe package and uses synthetic practice and roster inputs. The alpha.1 rollout and its app remain the signup and onboarding session's responsibility. The alpha.2 upgrade will use their exact qualified base. [Feature 1 handoff](https://github.com/opensoft/openPractice-spec/tree/60ad5e65e4e87a5a3e1ae8c5f2dd4fcde4b44c0d/specs/002-patient-registry) · [Approved foundation](https://github.com/opensoft/openPractice-spec/blob/5e34a07951bbcebd0215270967160028fde746b3/openspec/changes/define-mvp-practice-foundation/owner-ratification.md)

## Portable unit checks

From the code leg on Windows:

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
py -3.12 -B -m unittest discover -s tests/registry -v
```

The test-first increment covers Frappe package metadata and the internal named staff grant policy. An authenticated identity and current role grant must match the requested practice, office and capability. Unverified states and reserved or ungranted identities are denied. The caller resolves the session, grant, required capability and scope from server state. The unit tests run without network services and do not require patient data.

## Planned bench verification

Use the pinned Linux target in [runtime-lock.yml](runtime-lock.yml) when wiring the disposable bench and CI. The base packages ERPNext, while the standalone site installs Frappe and openPractice only. Check the running Frappe commit, Python, database and Redis images and the app list before counting integration evidence. The first hosted signup-to-registry smoke uses the qualified alpha.1 setup with a separately granted synthetic registrar. Bench install, HTTP session and storage verification are still pending.
