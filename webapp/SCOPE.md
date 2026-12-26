# EvalAI migration

The first comparison point was EvalAI at bab82cb867029224d5c74149202eb10884373b62, including the local badge work. The application now follows 3ac510a9 and also builds on 3e21ea2d. All application changes belong in webapp. Use real Django data and the original controllers, serializers, models, templates and tests to resolve behavior. The approved interactive walkthrough supplies the design. It must never be loaded as application code or used as a source of runtime results.

## User acceptance criteria

- Run locally in a new directory, with a working backend, tests and a code review. Keep the existing EvalAI checkout and walkthrough intact.
- Account for the 56 original router states and 27 dialogs, including their role, status, error, loading and empty paths. Preserve original URLs, team and challenge rules, scoring, ranking, file access and the separate Django staff interface. The 27 original admin models, 332 model fields and original template conditions are review inventories. Their counts are not proof of behavior.
- Retain the original EvalAI images and logo, Geist and Geist Mono, the mountain graphic, cross-period search, moving partners and community quotes, featured challenges, host citation, calls to action and footer. Put metrics and partner logos before How it works. Keep the landing page free of key dates and a leaderboard preview.
- Land on Challenges after sign-in unless an intended destination was supplied. Verify registration closure in Participate, including the experience for already-registered teams. Remember explicit cookie choices between visits.
- Include the six approved additions. Support search with saved and joined filters, discussions, phase reruns, announcements, final evaluation and launch rehearsal.
- Provide an accessible feature list with review evidence and identify differences, limits and unverified external actions. Do not equate an interface implementation with live service parity or security certification.

## Verification boundaries

Browser tests must exercise public routes and dialogs, keyboard use, and mobile layouts. Django request tests must check permissions, persisted transitions, and database results. Test against separate local PostgreSQL and queue services. Do not send external mail, run arbitrary uploaded code, spend cloud resources or touch real EvalAI user data. Use the existing approved evaluation logic as the reference, and clearly label the safe local scoring example. Verify dependencies, check the production build, and review the code against the original specification and repository standards separately.
