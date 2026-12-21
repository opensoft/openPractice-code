# openPractice · family visits and facility rounds

A local exercise for Feature 006. All names, grants, travel times, visits and prices are fictional. Keep it on loopback. Never enter real information or expose this server to a network.

From the openPractice-code root with Python 3.10 or later, run

```sh
PYTHONPATH=src python3 apps/rounds_lab/server.py
```

Open [the local exercise](http://127.0.0.1:8030/). Every fresh visit to the root opens a separate exercise. Forms are single use. Use My Accounts to switch roles and Sign out to reset. The server keeps up to 32 exercises in memory. Stopping it discards everything.

## Try the three journeys

1. Choose **Login** then **Sign in** for Maya’s existing workplace roles. Alternatively, **Register** then **Simulate email verification** and **Sign in** to start fresh without any roles. Choose **Add Login** and **Register selected**. Maya and her three children start without invitations. Registration alone leaves each relationship pending. **Simulate practice approval** represents a separate reviewer. Choose **Schedule family**, select any subset, then **Find appointments**. All four fit in a 90-minute block with four independent appointment references. Use the returning user for the next two journeys.
2. From **My Accounts** open **Willow Court**. Choose **Resident A4** and **Add to rounds**. The practice gets a request without a provider or date. Adding A5 leaves a separate request awaiting a duration estimate. A published window allows the facility to book these requests in the exercise.
3. Return to **My Accounts** and choose **Plan rounds**. The default 180 minutes include 45 minutes of driving, 15 minutes of setup and 15 minutes of buffer. Seven 15-minute visits fit. The previous order takes 65 minutes of driving and fits five. Change either endpoint, the window or the margin and recalculate. **Rebalance week** uses an independent four-site example. It keeps East 1 on Monday and saves 60 minutes of driving over two days.

The returning fixture has separate scheduling and coverage management grants on its staff assignment. Scheduling alone lets staff compare routes. Only coverage managers can see labor costs, change margins and calculate coverage prices.

Coverage examples reserve the whole window and assume zero clinical receipts. For a $405 cost and 25% target margin, the simulated charge is $540 per round or $2,340 per month for 52 rounds a year. The visit estimate is separate. Both fee options use the full cost calculation to avoid rounding fractional provider hours too early. There is no contract, invoice or guarantee.

## Offer Wednesday capacity and book from Willow Court

1. In **Plan rounds**, open **Wednesday round**. Dr. Choi has 9 AM to 11 AM. An office departure uses 25 minutes outbound, 5 minutes for setup, up to 30 minutes to return and a 15-minute buffer. That leaves 45 minutes for residents. Try **Allow home departure**, select the provider’s home and **Update capacity** to see 60 minutes. Withdrawing permission resets the departure to the office. A missing return estimate blocks publication. The reviewed 35-minute fallback leaves 40 minutes from the office.
2. Keep the default office departure, fixed hours and dated estimates. Choose **Publish sample round**, then **My Accounts** and **Willow Court**. Add A4 and A5 to rounds alongside the three existing requests. Open **Round calendar**, select everyone and choose **Book or request selected**. A1–A3 fill the window. A4 needs more capacity and A5 needs a duration estimate. Both stay in the shared queue. The calendar shows the booked visits without the provider’s private departure details.
3. Choose **Prepare visit list** and **Verify prepared list**. A different selection, changed visible visits or ended access invalidates the old preview. This creates no file or export permission. Return to the provider view for remaining capacity, requests and holds. **Simulate transfer** moves A4 out of the Willow Court queue. Previously booked time stays reserved for practice review.

## Offer Friday capacity for an extra request

1. After booking A1–A3 above, leave A4 at Willow Court. Open **My Accounts**, **Plan rounds**, **Wednesday round** and **Review Friday coverage**. Friday starts on demand. Choose **Confirm Friday availability** to compare two 90-minute blocks. After travel, setup and buffer, Dr. Kim has 50 minutes for visits and Dr. Lee has 30.
2. Choose **Offer Friday to A4**. The practice holds 15 minutes with Dr. Kim and keeps 35 minutes free. A5 still needs a visit estimate. The offer leaves Wednesday unchanged.
3. Switch through **My Accounts** to **Willow Court** and open **Round calendar**. Choose **Decline for Resident A4** to release the hold and leave the request open. The practice can offer it again. Choose **Accept for Resident A4** to book Friday from 13:15 to 13:30 and remove A4 from the request list.
4. Try **Simulate transfer** from **Plan rounds** after proposing or accepting. The old facility loses the visit. Staff see the reserved minutes held for review and cannot offer them a second time.

The exercise uses UTC as the fictional practice clock. Both fixed and flexible rounds respect the approved limit. Changing a published window and resolving held requests are outside this exercise. Reload to start over. The multi-site route and weekly comparisons remain separate previews.

## Book recurring visits at Willow Court

1. Choose **Login**, **Sign in**, **Plan rounds** and **Standing rounds**. Review Dr. Lee’s schedule starting January 11. A three-hour Monday, two-hour Wednesday and confirmed 90-minute Friday allow 120, 60 and 30 minutes of visits respectively after both drives, setup and buffer. January 15 awaits confirmation and January 20 is blocked by leave.
2. Select **Publish standing rounds**, then **My Accounts**, **Willow Court** and **Recurring rounds**. The default six dates include four bookable visits. Select **Skip Wed, Jan 13** and **Update preview** to reduce that to three.
3. Choose **Review available visits** to see the exact times, then **Book 3 visits**. The calendar lists the three visits. **Back to roster** shows the next one alongside any independent request. The current Wednesday and Friday examples stay separate.
4. Try a second resident. The first visit now starts at 9:45 AM. Once two 15-minute visits fill Friday, other dates can still be booked. **Every fourth Monday** gives January 11, February 8 and March 8. Existing dates keep their appointments.
5. Return to **Plan rounds** and **Standing rounds** to inspect the minutes left by date. After booking A4, **Simulate transfer** keeps those minutes reserved for staff review. The old facility loses access to A4.

Only the available dates in a single reviewed selection are confirmed together. A changed selection, admission, estimate, grant or capacity requires a fresh review. Skipping a date during preview leaves existing reservations intact. The demonstration uses one clinician and one confirmed window per date in a single exercise. Independent browser exercises share no capacity. No live calendar or clinical record is changed.

## Cover a standing round after a callout

1. Book visits that include January 11 at Willow Court. For a two-resident example, book A1 and A4 before simulating a transfer.
2. In **My Accounts**, choose **Plan rounds**, **Standing rounds** and **Simulate Dr. Lee calling out**. Monday’s visits go on hold. Their minutes stay reserved and the other dates keep their original provider.
3. Compare the clinicians who can keep every appointment at its original time. Dr. Kim needs 30 minutes of driving and Dr. Choi needs 45. Another commitment overlaps Dr. Patel’s drive. Choose **Offer Dr. Kim**.
4. In **My Accounts**, choose **Willow Court** and **Round calendar**. Check the provider and all start and end times. **Accept replacement** confirms the day together. **Decline replacement** keeps the visits on hold so staff can make a new offer.

### When a single substitute cannot cover the day

With A1 and A4 booked, choose **Simulate shorter windows** after the callout and before sending an offer. Dr. Kim must finish by 9:45 AM to drive back and keep the buffer. Dr. Choi can leave at 9:15 AM and arrive in time to start at 9:45 AM after setup. The two trips require 75 minutes of driving altogether.

Choose **Offer both clinicians**. Willow Court can review each provider alongside the original time and accept or decline both visits together. After declining, staff can **Restore full windows** and offer a single clinician. An old approval cannot confirm a later offer.

This example covers one site on the first Monday, with up to two substitutes and one handoff between visits. It prefers one clinician when possible. Otherwise it selects the complete pair with the least driving. A transfer, expired access or unavailable substitute can prevent approval. The practice must review unresolved holds. The example does not dispatch a provider, record attendance or change payroll.

## Follow Monday rounds at Willow Court

1. Book A1 and A4 for January 11. Keep Dr. Lee or accept the two-clinician offer above. The following times assume Dr. Kim and Dr. Choi are covering the round.
2. In **Willow Court → Round calendar → Monday progress**, mark A1 ready and A4 unavailable. The example gives the Willow Court coordinator explicit coordination permission in addition to roster and scheduling access. A held visit is excluded. A replacement needs a new readiness report.
3. In **My Accounts → Plan rounds → Standing rounds → Monday progress**, choose **Dr. Kim left 15 min late**. The expected start moves from 9:30 to 9:35 AM. The practice sees five minutes beyond the available patient time. The original booking and Dr. Choi’s trip stay unchanged.
4. Return to Willow Court’s **Monday progress**. The estimated arrival is 9:25–9:35 AM. The coordinator sees no departure, route or buffer details. Mark A4 ready when available.
5. In the staff view, choose **Dr. Kim arrived at 9:30 AM**. Both views now show the reported arrival. The first departure closes this Monday to further direct bookings and pre-trip callouts. Other dates remain available.

This local exercise uses fixed example reports, a five-minute setup allowance and an illustrative arrival range of five minutes on either side of the estimate. Readiness never starts contact or changes a reservation. No GPS, live messaging, attendance, clinical or payroll update occurs.

## Skip and return to a booked resident

1. Start a fresh walkthrough, book A1 and A4 in order for January 11 and keep Dr. Lee. In Willow Court’s **Monday progress**, mark A1 unavailable and A4 ready.
2. In **Plan rounds → Standing rounds → Monday progress**, report Dr. Lee leaving 15 minutes late and arriving at 9:40 AM. Choose **Skip A1 for now** and then **Start A4 at 9:45 AM**.
3. Return to Willow Court’s **Monday progress**. A4 is in progress and its readiness controls are closed. Mark A1 ready.
4. Back in Dr. Lee’s worklist, end A4 at 10 AM. Choose **Return to A1 at 10:00 AM** and end A1 at 10:15. Willow Court sees both visits as seen. Both retain their original bookings and billing holds.

The example links one staff grant to Dr. Lee for contact. Reporting another provider’s trip gives no contact rights. The worklist offers ready visits in booking order. It checks that the full visit fits the admission, staff access and patient window. A delay can put a visit up for review. Simulated time advances by the planned duration. Finish an active visit before simulating a transfer of that resident. Oak Terrace’s separate **Provider rounds** exercise covers documentation and closeout.

## Close the round with one missed visit

1. Follow the first two steps above. Leave A1 unavailable. End A4 at 10 AM.
2. Choose **Resident unavailable** as A1’s reason. Leave A4’s documentation open or choose **Wrap A4 · 09:45** to simulate finishing it.
3. Select **Review closeout**. Check the 30 booked minutes, 15 simulated contact minutes, 15 minutes still to schedule and two billing holds. **Back to visits** lets you revise the decisions. Previewing leaves the round open.
4. Select **Confirm closeout**. Dr. Lee owns any unfinished documentation. A1 returns to the sample scheduling queue with a reason. The original appointment times, remaining capacity and billing holds stay intact.
5. Open **Willow Court**. The roster advances to the next booking. Staff with coordination access see A1 as **Needs scheduling** and A4 as **Seen** in the calendar and Monday progress. Reasons, documentation and billing details stay with the practice.

6. In **Monday progress**, choose **Review replacement for A1 · 09:30**. With the original four dates booked for each resident, the first available time is Monday, February 8 at 9:30 AM. **Keep waiting** dismisses the offer without reserving any time.
7. Review again and select **Confirm replacement**. The calendar shows the original as **Rebooked** and a separate 15-minute visit with Dr. Lee on February 8. Other visits keep their times. In the practice’s **Monday progress**, **Returned at closeout** stays at 15 minutes and **Still to schedule** falls to zero. Both billing holds remain.

The facility reviews one missed visit at a time. The example uses the earliest later confirmed window with enough published time, leaving two calendar days between commitments for that resident. The missed visit itself does not count toward spacing. A changed appointment time requires another review. If coverage is withdrawn after booking, the replacement goes on hold and its minutes return to the outstanding total. The facility cannot book a second replacement.

The queue and assignments exist only in this walkthrough. A changed roster requires practice reconciliation before the round can close. Contact durations are simulated and never become training observations, clinical records, payroll entries or claims.

## Request a follow-up after a completed visit

1. Close Monday’s round as above with A1 missed and A4 seen. Dr. Lee can request a follow-up for A4 with or without completing the separate documentation step.
2. Choose **Request follow-up for A4 · Mon Feb 08**. The example uses the original 15 minutes with Dr. Lee and requires two calendar days between visits. It checks the published time left after travel, overhead, buffer and other bookings. If no date fits, review the schedule later.
3. Switch through **My Accounts** to **Willow Court**. A4 has a **Pending** request for February 8. The roster includes those 15 minutes once. The visit has no reserved time. A new recurring checkup for A4 on that date needs review. A1 can still take an available slot through the separate missed-visit flow.

The request needs an active admission and the assigned clinician’s scheduling and rounds permissions. It leaves the closed round, documentation and billing holds intact. The undated route preview excludes dated requests. This exercise stops at demand intake. It sends no message and creates no appointment, chart entry or charge.

## Try a different enrollment, visit pattern or weekly plan

- On a fresh **Sign in**, choose **Add Login**. **Link existing patient** sends Maya’s fictional details for a private match. Practice approval is still required. On a separate run, **Accept invitation** simulates an independent identity check and redeems a single-use invitation for Maya alone. The invitation stays inside the exercise. No email or registry lookup occurs.
- Before publishing standing rounds, choose **Recurring rounds** at **Willow Court**. Select one resident and a pattern, then **Update preview**. This separate preview assumes 30 remaining provider minutes per date. The first Friday awaits confirmation and the next is covered. Select a date to skip it and update again. Changing the resident or pattern clears skips. This preview leaves the roster requests unchanged.
- In **Rebalance week**, choose **Simulate new booking** then **Approve proposal**. The outdated proposal cannot be approved. **Refresh proposal** includes the new Wednesday visit at West 2. Approving or declining the updated proposal records a decision in memory. This models one weekly run. No background job runs and no schedule is published.

## Review one person at a time and compare provider capacity

- In **Add Login**, select **Reuse household details** and choose a separate contact for Eli. After **Register selected**, keep Eli pending and choose **Simulate partial approval**. The other three can schedule a 70-minute block. Return to **My Accounts** and **Review pending registrations** to complete Eli’s review. The sample contact and guarantor answers confer no payment or chart permissions.
- Request a visit for A4 in **Willow Court**, then open **Plan rounds** and **Split weekly requests**. Three hours Monday and two hours Wednesday each include 40 minutes of driving, 10 minutes of setup and 10 minutes of buffer. Existing work consumes 90 and 45 minutes respectively. Two visits fit Monday and one Wednesday. **Simulate Friday coverage** makes 30 more minutes available for overflow. A5 still needs a duration. Each site is a separate what-if using current request durations. The preview does not pool or reserve capacity across facilities.
- Under **Compare estimates**, three reviewed Monday mornings inform the duration for A1, one directed trip, Willow Court setup and a separate cross-city leg. An interrupted checkup is excluded. **Use reviewed times** changes the route preview and the next Rebalance comparison. The original requests and calendar stay intact. **Restore practice estimates** switches the scenario back. These examples use fixed synthetic observation groups and no live routing or chart connections.

## Try the staff and facility roles

Choose **Login** then **Sign in**. The returning example includes several independent staff duties. Use **My Accounts** to switch roles and **Sign out** to reset.

- **Provider rounds** starts with eight scheduled Oak Terrace visits, separate from incoming requests. Choose **Skip B8**, **Start B7**, and **End B7**. Select **Requested another day** under **Reason for B8**, then **Close round**. Seven residents were seen. Five visits are wrapped, two charts go to Dr. Lee and one missed visit returns to the local queue. Billing holds stay intact. To try a return instead, before closing switch to **Oak Terrace** and **Visit readiness**, mark B8 ready, then return to **Provider rounds** to see B8 under the same appointment.
- **Territories** shows a weekly shortage of eight hours in North. Try **Simulate North hire**. The Friday comparison in South uses one hour of spare capacity. Maple House and Park View fit separately. Together they require 98 minutes. Revenue, loaded time and other costs are synthetic estimates. The example uses one uncovered interval per area, day and qualification.
- **Relationships** illustrates the openCRM boundary for one child, a nonpatient guarantor and a facility lead. Try **Simulate offline follow-up**, then **Withdraw** or **Retry locally**. Onboarding Maple House in openPractice removes the site from the prospect list. A current service relationship gives the organization a customer role without granting a portal login. This example models one service interval per site. No real connector, contact, permission, schedule, chart or financial record changes.

## Compare dated coverage, shared charges and visit estimates

Choose **Login** and **Sign in** for the fictional workplace roles. Switch through **My Accounts** between exercises.

- **Coverage pricing** shows Oak Terrace with no patient visits. At 25% and a reserved cost of $405, 52 Tuesdays in 2027 yield $540 per round or $2,340 a month. Either option projects $7,020 annual operating profit. Select 2030 and **Compare fees** to see 53 Tuesdays and a $2,385 retainer. Skip the first Tuesday or change the site margin to compare alternatives. The practice margin is shared with **Plan rounds**. Its route card uses a fixed 52-round illustration. The dated simulation assumes the same reserved cost each week and twelve full monthly periods. It cannot activate terms, establish fair market value or issue a bill.
- **Billing visibility** shows a $300 sample service split into $75 for Oak Terrace, $45 for the patient and $180 for insurance. Choose **Patient billed**, **Save visibility**, then **Simulate service permission**. In **Oak Terrace · Finance**, check that only $75 and $45 appear. Choose **Prepare summary**, switch back to the practice, and withdraw service permission. Return to finance and choose **View prepared summary**. Only the facility share remains. No file or money changes hands. This example is independent of the current round and its billing holds.
- **Visit estimates** lets a provider set a 30-minute override for Willow Court resident A1. Try **Stale openHealthHub estimate**, then check **Willow Court** for the resulting minutes. **Connectors off** keeps the override. **Clear override** with connectors off leaves the checkup pending review. The provider can restore the original estimate with **Reset example**. The current checkup estimate also applies to unbooked dates in a published series. Existing appointments keep their original durations. The Rebalance example and original request remain independent. Direct openChart and hub inputs are fictional.

## Find family appointments around rounds

1. Register Maya and all three children, simulate practice approval and choose **Schedule family**. The default search keeps the 90-minute group together with Dr. Rivera. Choose **Either Monday** and **Any eligible provider** to compare days and clinicians at the same clinic.
2. Give Nia an **Extended** visit, choose Nia under **Who goes first?**, and select **Monday, January 11**, **Before noon** and **Dr. Lee**. No complete block is available. Use **Change search** to keep the group and preferences, then choose **Noon or later**.
3. Choose **12:00 PM – 1:40 PM**. Nia and Maya each have 30 minutes. Eli and Theo each have 20. All four appointments have their own references. A change in access or availability during confirmation prevents the entire booking.

The sample clinic offers standard visits and extended visits that add ten minutes and require a consultation room. Dr. Rivera has the room in the morning. Dr. Lee has it in the afternoon. The planner protects Dr. Lee’s entire January 11 morning trip, including both drives, setup and buffer, even before residents are booked. Patients see only the clinic options. Moving a subset retains the same provider. Each search applies to one practice, clinic and local calendar. There are no live calendar holds or writes.

## Return to the latest family booking

After confirming a family visit, switch to **Plan rounds** or **Willow Court** with the returning login. Choose **My Accounts**, **Schedule family** and **View latest booking** to see the appointment times again. You can still prepare for eligible visits. An unfinished search leaves the latest confirmed group in place.

This shortcut shows only the most recently confirmed group in the current exercise. It omits cancelled appointments and requires the original scheduling grants to remain active. A new grant does not restore the earlier confirmation. Signing out clears the exercise.

## Check one person’s next appointment

In **My Accounts**, choose **Next visit for Nia**. Before booking, check the empty state. Book Nia for January 4 and move her to the following Monday. Then book a sibling separately. Return to Nia’s next visit to see her new clinic time, even though the sibling has the latest booking.

The clinic lists appointments booked in this exercise under the same active patient grant. It requires both view and scheduling permission. The fixture uses UTC. Appointments whose start time has passed and cancelled visits drop out. No other family member’s appointments appear here.

## Inspect the drive between stops

In **Plan rounds**, check the four drives from home to Willow Court, Oak Terrace, Pine House and back to the office. They take 10, 10, 10 and 15 minutes. Under **Compare estimates**, choose **Use reviewed times**. The first leg now takes 15 minutes and the total rises to 50. Changing either endpoint recomputes the route. The staff preview uses generic endpoint labels and shows no residential address.

## Prepare a family visit and review access

- In **My Accounts**, open **Caregiver access**. The sample reviewer can compare two independently verified representatives for one child. The first has scheduling permission for one day and the second can view balances for two days. Prepare the first caregiver’s summary, revoke scheduling access or advance one day, then check the summary. The other caregiver keeps their separate permission. The example clock is isolated.
- Register all four family members, simulate practice approval, book the 90-minute block and select **Prepare for visits**. Maya and Nia have separate sample approvals to share a reminder destination unless either uses a separate contact. Eli has a different destination. Theo has no reminder approval. Try Maya and Nia first, then add Eli. The preview never sends a message.
- **Check in ready visits** checks the current appointment and permission for each person. In the four-person sample Maya and Theo are ready, Nia needs intake and Eli is not ready. Complete Nia’s sample intake to allow check-in. Checked-in visits stay in place. Moving a visit requires fresh readiness and intake checks. This exercise records local check-in state only.
- In **Plan rounds → Compare clinicians**, compare next Monday’s options. Dr. Choi’s credential expires, leaving seven of nine visits uncovered. Approving Dr. Kim as a substitute restores all nine. One shared scanner available between 9:30 and 11:30 limits the team to seven. When Dr. Kim is on leave, only Dr. Lee’s two visits remain. Each comparison uses supplied availability and credentials for one practice, site, service and day. The baseline stays unchanged.

## Change the plan

- On the family confirmation page, select Nia and Eli, then **Move selected visits**. Choose a new time on the following Monday. Their visits move together and retain their original references. Maya and Theo keep their appointments. Leaving before confirmation changes nothing.
- After requesting a visit for Resident A4 at Willow Court, choose **Plan rounds** and **Simulate transfer**. A4 leaves Willow Court and appears at Oak Terrace. The practice holds the original request for review. The new facility can request a visit without seeing the previous request. This exercise models a trusted change to a service period.
- Choose **Compare clinicians** to see an independent example for nine visits at one facility. Four clinicians are on the roster, three are eligible and two have confirmed availability. Reserving 60 minutes per clinician for travel and overhead leaves 120 and 60 visit minutes. All nine visits fit. A one-clinician cap or a single shared assistant reduces the count to seven. If Dr. Choi calls out, four visits fit.

The parallel comparison considers a single day, a single site and one block per clinician. It tries up to 128 partial schedules per step, in request priority order. It may miss an optimal assignment. It does not infer clinical priorities, credentialing or coverage from the number of staff on the roster.

## Repeat the checks

```sh
export PYTHONPATH=src
python3 -m unittest discover -s tests/patient_portal
python3 -m unittest discover -s tests -p test_group_scheduling.py
python3 -m unittest open_practice.tests.test_rounds_simulator open_practice.tests.test_parallel_rounds
python3 -m unittest open_practice.tests.test_recurring_rounds open_practice.tests.test_rebalance
python3 -m unittest open_practice.tests.test_weekly_capacity open_practice.tests.test_timing_history
python3 -m unittest open_practice.tests.test_rounds_session open_practice.tests.test_territories
python3 -m unittest open_practice.tests.test_scheduling_facts open_practice.tests.test_coverage_pricing
python3 -m unittest open_practice.tests.test_family_coordination open_practice.tests.test_rounds_eligibility
python3 -m unittest open_practice.tests.test_published_rounds open_practice.tests.test_rounds_travel
python3 -m unittest open_practice.tests.test_rounds_offers open_practice.tests.test_relief_coverage
python3 -m unittest open_practice.tests.test_standing_book open_practice.tests.test_standing_capacity
python3 -m unittest open_practice.tests.test_round_rebooking
python3 -m unittest open_practice.tests.test_cover_candidates open_practice.tests.test_standing_cover
python3 -m unittest open_practice.tests.test_round_arrival open_practice.tests.test_round_dispatch open_practice.tests.test_round_queue open_practice.tests.test_round_reconciliation
python3 -m unittest discover -s apps/rounds_lab -p 'test*.py'
# Requires Playwright and Chromium. CHROMIUM_PATH can select a local Chromium.
python3 apps/rounds_lab/browser_check.py
```

The browser check starts a separate server on an ephemeral loopback port. It checks desktop and mobile widths. The portal visit tools workflow runs these checks alongside the existing calendar and Flutter fixtures.

## Boundaries

The in-memory models expect a trusted identity, reviewed evidence, a practice-local day and authorized timing estimates. The fixture provides these inputs. It has no password store, durable patient registry, EHR, openCRM, live calendar, geocoder, payment or messaging connection. Route comparison considers up to three sites in a block and prioritizes requested visits in input order. The two-window example moves whole sites. It cannot assign an entire practice or run a weekly job. Neither feature publishes a schedule.
