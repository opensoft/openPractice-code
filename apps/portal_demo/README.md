# openPractice v0.3.0 local portal

This opt-in UI runs the synthetic SQL portal and the reviewed rounds adapters together. The HTML and Flutter web clients share the saved synthetic records. The in-memory `apps/rounds_lab` examples are separate. Use one local process on loopback with a private data directory. The logins, registry matches, independent representation reviews, clinic offers and prior rounds are fictional. Anyone with access to this demo can select these personas. Never use actual records, credentials or external delivery.

## Run locally

From the code root with the project's Python dependencies installed, choose a new private folder outside the checkout. For example, in a Linux shell, run

```sh
data="$(mktemp -d)"
printf '%s\n' "$data"
PYTHONPATH=src python3 -B apps/portal_demo/server.py --data "$data"
```

Open [the local portal](http://127.0.0.1:8030/). Save the printed directory and pass that same path again to reopen the data. Use a different empty folder for another rehearsal. The optional `--container` switch is only for a private internal network behind a loopback proxy.

The app uses one SQLite file per directory. It preserves synthetic login registration, intake, representation grants, confirmed visits, demand, reviewed measurements and proposal decisions. Temporary sessions and unconfirmed offers end on restart. The fixed provider, staff and facility assignments are reloaded from the fixtures. The synthetic clock is Monday, January 4, 2027 UTC.

### Website reference

Meds Rx is the first website exercising this journey locally. A test host can call
`serve(directory, port=0, display_name="Meds Rx")` with a new private directory.
The optional name is presentation only. The fixture keeps its original practice
key, account checks and service assignments. Only use this host on loopback
with fictional accounts.

The website hands off through one Login link without account information.
The portal handles registration, simulated verification, sign-in, My Accounts
and logout. Billing appears inside My Accounts after sign-in. It reports
unavailability in this exercise. No balance, account number, statement or
payment action is available. A later billing integration must authorize each
financial operation separately.

## Exercise the integrations

In **My Accounts**, choose **Visits for** a family member with scheduling permission. The portal shows the next confirmed appointment and any later ones for that person alone. The fixture only grants appointment details through scheduling permission. View-only relationships do not include calendar details. For an eligible visit before its cutoff, choose **Cancel visit** and review the person, time, clinician and location. **Keep visit** leaves it in place. **Confirm cancellation** releases only that appointment. Visits requiring staff review have no immediate cancellation action.

Choose **Find next available day** after selecting a date or range. The portal checks later published days in order and stops at the first with consecutive visits for everyone selected. It keeps your provider and time filters. Review the times before confirming.

Choose **Find family follow-up** to look for another block on a later published day with the same provider. The search starts with the same people in visit order, even when you open it from a child’s appointment. Adjust the selection or filters as needed. **Confirm appointments** adds new visits and leaves the original booking intact.

For a consecutive family booking made by this login, **Move family together** lets you review every person and choose another contiguous block at the same office. You need current scheduling access for everyone. Each appointment keeps its duration and order. If one time becomes unavailable, the whole family keeps its original appointments.

Choose **Review family cancellation** to see everyone in an intact family booking and their appointment times. **Keep family visits** leaves the booking unchanged. Choose **Keep** beside each person who should stay booked. **Include** puts them back in the cancellation. Check the count and each name before choosing **Confirm family cancellation**. Only the selected visits are cancelled, together, if the entire booking and all permissions still match.

Choose **Move visit** for an eligible appointment. Review the original visit and the available times of the same length at that office. **Confirm move to** shows the replacement date, time, clinician and location. The original stays booked until the new time is secured. A change affects only the selected visit, even if you booked family members together.

1. Sign in as Maya. Choose **Add Login**, register all four patients or a subset, then simulate a registry match. For mixed permissions, select just one person and choose **Simulate view-only approval**. Then choose **Simulate practice approval** for the others. My Accounts shows the view-only relationship and its expiry. Only people with scheduling permission appear under **Schedule family**. Select **My Accounts** to see the approved patients. Use **Register** from the login screen for Lea’s independent household with no staff or facility access.
2. Choose **Schedule family** and **Find appointments**. Filter the whole group by day, provider and **Morning** or **Afternoon**. Choose a start day and then **Through** a later day to include both dates and all days between. Each offer still fits the entire family on one day. Select a single day to narrow the range or **Any day** to clear it. Every visit must fit on the chosen side of noon UTC. Choose **Any time** to clear that preference. Use **Show more appointments** to expand a list of ten results. Each expansion refreshes availability for the entire selection, so a time taken by another family drops out. Use **Move** to swap adjacent visits of equal length. Each swap repeats the search with the current filters. Changing the selected people starts a new order. Review the updated itinerary and confirm the block. Four visits take 90 minutes. The server verifies availability again and confirms the whole group together. Each family has its own appointment list. For a conflict, have both households search in separate browser profiles before either confirms. To test an access change after booking, choose **Review family access** from My Accounts. **Simulate revocation** ends that relationship for this login. The other people stay connected, and appointments stay on the practice calendar. To request access again, choose **Add Login** (or **Review registrations**) and **Request new review** for that person. Simulate another registry match and a new independent practice decision. Approval issues a fresh relationship with its own permissions. Old offers remain invalid.
3. Open **Willow Court**, select residents and use **Add to rounds**. Return to **My Accounts**, choose **Plan rounds** and **Rebalance week**. In either demo, confirm all three prior Willow Court closeouts to learn 12 minutes to the facility and 18 minutes back, plus setup and resident time. Closeouts without a reviewed return keep the fallback. Use a fresh demo directory for three complete measurements. Compare again and approve or decline. This runs the Monday job on demand. Approval saves a staff preference and leaves confirmed calendars alone.

### Request weekly rounds

On a facility roster select one or more available residents, then choose **Save draft**. Review the Monday, Wednesday and Friday examples. **Submit saved draft** sends one undated request per resident. Choose **Request only** for one visit per resident. For another Monday, Wednesday or Friday in the weekly or four-week schedule, select **Choose a later date** and pick one date. **First week and repeat options** takes you back without submitting. Only that date needs to be within the admission and coordinator’s access period. Each request awaits review and can be moved or withdrawn independently. **Request 3 Mondays**, **Request 3 Wednesdays** and **Request 3 on-demand Fridays** send all three dates for each resident to practice review, including visits that exceed the example window.

**Pending by date** sums the dated requests you can see at this facility. Each occurrence counts once. Moving or withdrawing a request updates the daily totals. These minutes use the estimates at submission. The practice may use newer estimates for planning. Undated visits stay in a separate total.

**Every 2 weeks** lists three dates 14 days apart. **Every 4 weeks** lists three dates 28 days apart on the same weekday. Review every date before submitting the shared roster. A transfer or expiry before the last date can make a shorter schedule necessary. The practice reviews each request separately. Friday coverage still requires confirmation for each date. Moving a single request within its week leaves the other dates unchanged.

**Request Mondays and Wednesdays for 3 weeks** sends six dated requests per resident together. This option requires service and coordinator access on every date. The practice reviews any overflow. Moving or withdrawing one visit keeps the others in place.

When one resident has several pending dates on the same weekday, **Move 3 dates** (or the count shown) lists alternate weekdays available for every visible visit. Check each old and new date, then choose **Keep dates** or **Confirm new dates**. Each request stays in its original week. The practice still reviews each visit, even when it has confirmed a Friday shift. A conflicting change leaves the whole move unapplied.

Choose **Add a date** to request another visit for a resident already on the list. Check the existing dates and current estimate, then select one additional date. The original requests and shared draft stay in place. The new request adds demand for practice review without reserving provider time.

To withdraw several pending dates for one resident, choose **Review 3 dates** (or the count shown). Check the dates and minutes visible to your current facility login, then keep or withdraw those requests together. Other residents, dates outside your permission and booked visits are unchanged.

For multiple pending requests on one date, choose **Review withdrawal**. Check the facility, date and list of residents. **Keep requests** leaves them in the queue. **Confirm withdrawal** archives all the displayed requests together. Other dates, appointments and provider coverage remain unchanged.

When two or more requests share a date, **Move 2 requests** (or the displayed count) moves that date’s visible group together. Only dates available to every member appear. If another shift changes that group before you submit, review the refreshed list and try again. The practice still needs to confirm Friday coverage.

Choose **Move** to switch a pending visit between Monday, Wednesday and Friday in the same week. Only that resident and date change. Friday always needs practice confirmation. Neither option reserves a slot. The request retains its original submitted minutes and the practice can still compare current estimates.

To remove one pending visit, choose **Withdraw** for that resident and date. The other visits stay in the queue. Withdrawing the last pending date makes the resident selectable again. The demo keeps the original request and withdrawal together in its local history.

Sign in again to see the dated requests on the roster and in **Plan rounds**. These requests stay separate from undated demand in Rebalance. They do not reserve time or confirm Friday coverage.

The demo uses local offer rows and the owner's transaction boundary. It does not contact a live identity provider, Frappe site, EHR, CRM, email service or calendar. No scheduled background jobs run.

### Compare dated visits across sites

Request three Mondays or three Wednesdays at several facilities, then open **Plan rounds** and **Capacity by requested date**. Each date uses one provider and a single morning block across up to three stops. Monday has a 180-minute block and Wednesday has a separate 120-minute block. Each protects its own existing workload in the first week. The preview considers earlier discharge deadlines first, then shorter visits for equal deadlines. Later weeks assume that the same provider and travel estimates are available with no other commitments. The preview uses current visit forecasts, checks each dated visit can finish before or at discharge and leaves the saved requests intact. Friday requests remain pending until coverage is confirmed.

**Weekly coverage** totals dated requests and current patient minutes for each week. Pending minutes show the remaining patient work after fitting primary routes and confirmed Friday coverage. Provider minutes count the full shifts on requested dates, including time needed for travel and existing work. Driving includes return trips. Compare alternatives separately before moving any requests.

Each dated route preview starts at 09:00 UTC. The staff planner shows each facility’s estimated arrival and departure, visit count and patient minutes, including existing work. Time on site includes setup and transitions. The finish time includes the drive to the selected endpoint. The safety buffer and unused minutes remain available after that drive. These estimates do not reserve appointments.

When dated visits remain, compare a second shift of the same length for Dr. Vale. The initial comparison keeps the first route fixed. The second route starts and ends at the office and covers only remaining visits at eligible sites. Dr. Vale does not serve River Grove in this example. The comparison assumes independent resources and reports unfilled requests. **If routes can change** shows a different grouping when it covers more visits or reduces total driving for exactly the same visits. The comparison protects existing work and counts both clinicians’ return trips. For example, request two visits each at Willow Court, Oak Terrace and Pine House on Jan 11. Grouping the northern sites together saves 30 driving minutes while keeping all six visits. To compare coverage, request all 12 available residents on Mondays. On Jan 11, Dr. Choi can cover Pine House and River Grove while Dr. Vale covers Willow Court and Oak Terrace. The preview makes no reservations and does not search every possible assignment.

When Wednesday’s office route leaves visits pending, the practice can compare using one or two confirmed Friday blocks that same week. The comparison keeps Friday’s existing requests and excludes duplicate residents and visits past discharge. It uses the confirmed minutes and each clinician’s own office round trip. A suggestion changes neither date.

When the Monday office route leaves visits pending, staff can compare using spare time on Wednesday of that same week. This separate option checks service deadlines and the Wednesday route, keeps existing work and all Wednesday requests, and skips residents already requested for Wednesday. It never changes a request or reserves time. Compare it independently of the home and second-provider options.

For Monday and Wednesday requests, authorized staff can compare Dr. Choi’s office route with starting or ending at home. The portal shows an alternative only when it retains the office visits and adds visits or reduces driving. It applies the same service deadlines and shift length. Evaluate this option separately from the two-clinician comparison. On a Friday with only Dr. Choi confirmed, the same comparison uses the confirmed 60 or 120 minutes. Office counts stay unchanged. Shared shifts and shifts for Dr. Vale use only the office.

### Confirm an on-demand Friday

For pending Friday visits, **Friday staffing option** compares extending the current office shifts or adding a second clinician. It keeps all visits that already fit, then compares remaining visits, extra provider minutes, team size and driving in that order. Review the date, provider times, visit counts and driving estimate. **Confirm suggested shifts** records the displayed team together for that Friday. A change in requests, coverage or the proposed route requires a new review. You can still adjust each shift independently. Weekly totals use confirmed shifts only. No visits are booked by confirming coverage.

With a pending Friday request, open **Plan rounds** and find **On-demand Friday coverage**. Choose a 60- or 120-minute block for that date. Choose each clinician independently. Dr. Choi and Dr. Vale can cover a date together or separately. Dr. Vale cannot visit River Grove. Each block includes its own office round trip, setup, contacts, transitions and buffer. The preview tries each clinician first and compares different groups of facilities for that clinician. The other clinician can pick up any remaining eligible visits. For three visits each at Willow Court and Oak Terrace with two 120-minute shifts, sending one clinician to each site saves five driving minutes. It favors more visits, then fewer driving minutes. Other assignments may be possible. Other Fridays remain unconfirmed. Withdraw the block to return to zero usable time. Each change is recorded locally. No visit is booked or cancelled.

### Compare staffing and shared equipment

Open **Oak Terrace**, add all three available residents to rounds, and open **Plan rounds**. Confirm the three Oak Terrace closeouts. In the Wednesday example, a single clinician fits three of four visits. Two can cover all four. If every visit needs the same kit and it is available only from 09:30 to 10:30, just two fit. This comparison uses one site at a time and makes no reservations.

## Checks

Run `PYTHONPATH=src python3 -B -m unittest discover -s apps/portal_demo`. The Playwright exercise requires Chromium at `/usr/bin/chromium` and **changes the demo data**. Use only a fresh, disposable instance. Set `DEMO` to its base URL. Run `python3 apps/portal_demo/browser_check.py exercise`, restart the host with the same data directory and run `python3 apps/portal_demo/browser_check.py persisted`.

## Flutter web client

Use the pinned SDK from `deploy/registry/runtime-lock.yml`. From the code root, build the portal and start **one** owner process for the data directory.

```sh
(
  cd apps/patient_portal
  flutter pub get --enforce-lockfile
  flutter analyze --no-pub
  flutter test --no-pub
  flutter build web --release --no-web-resources-cdn --no-pub --base-href /flutter/ --target lib/main.dart
)
PYTHONPATH=src python3 -B apps/portal_demo/server.py --data "$data" --flutter-web apps/patient_portal/build/web
```

Open [the Flutter portal](http://127.0.0.1:8030/flutter/) or follow the link from the HTML portal. Use a trusted Flutter web build in its dedicated output directory. Without the switch, the Flutter files and JSON endpoint stay disabled. The existing visit tools fixture still uses `tool/browser_fixture.dart`.

The two clients sign in separately. They share the same database, one-use command handling and scheduling services. Family approval, calendar offers and planner actions come from the local practice host. The browser only sends the action handle and selected synthetic member references. On an expired page reload before retrying. The Monday job runs on demand against the fictional clock.

With Playwright and Chromium installed, run `PYTHONPATH=src python3 -B apps/portal_demo/flutter_check.py apps/patient_portal/build/web` to exercise both desktop and mobile layouts on temporary sites.
