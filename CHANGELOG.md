# Changelog

## [0.5.0](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.4.5...0.5.0) (2027-01-01)


### ⚠ BREAKING CHANGES

* The `swarm_resumed` analysis column is removed from `SwarmColumns`. The ledger (now version 2) drops `resumed`, `final_cancelled`, `native_compaction_classes`, members' `background_cancelled` and meters' `suspended_cost`. `ended_by` no longer holds `operator` or `unknown`. Older inspect_swarm versions reject a version 2 ledger.

### Security

* **release:** publish only releases that pass the Release Please checks ([#299](https://github.com/meridianlabs-ai/inspect_swarm/issues/299)) ([253408d](https://github.com/meridianlabs-ai/inspect_swarm/commit/253408da574b3a2395250cfce6de784b5d5ce710))


### Features

* derive cost and token caps without a reserve ([#273](https://github.com/meridianlabs-ai/inspect_swarm/issues/273)) ([02e5112](https://github.com/meridianlabs-ai/inspect_swarm/commit/02e51127ba36f5b8667c41ca5b8d6960ee5438d1))
* hold sample limits in the swarm runtime ([#269](https://github.com/meridianlabs-ai/inspect_swarm/issues/269)) ([d18fe18](https://github.com/meridianlabs-ai/inspect_swarm/commit/d18fe180ae308838c665bcbf04e0c64eb94a2ae8))


### Bug Fixes

* drop the swarm's start-time cost-data check ([#312](https://github.com/meridianlabs-ai/inspect_swarm/issues/312)) ([5f54588](https://github.com/meridianlabs-ai/inspect_swarm/commit/5f54588792495020961bbf5f97194e668cbeb0a1))
* judge ledger completeness per call, drop fields and swarm_resumed, and narrow ended_by to held limits ([#301](https://github.com/meridianlabs-ai/inspect_swarm/issues/301)) ([2529c37](https://github.com/meridianlabs-ai/inspect_swarm/commit/2529c3768c66b6035ff2bb41676945412cd574f0))
* require inspect-ai 0.3.298 and drop the stale working-limit warning ([#289](https://github.com/meridianlabs-ai/inspect_swarm/issues/289)) ([1f20bc0](https://github.com/meridianlabs-ai/inspect_swarm/commit/1f20bc0ca127c03b67fc924187c838e4d6ca2899))
* swarms derive no caps after the solvers ([#300](https://github.com/meridianlabs-ai/inspect_swarm/issues/300)) ([e9612f0](https://github.com/meridianlabs-ai/inspect_swarm/commit/e9612f0f609607ac7293bf48226e4cfccfa05dc8))

## [0.4.5](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.4.4...0.4.5) (2026-12-09)


### Features

* automatic message injection ([#250](https://github.com/meridianlabs-ai/inspect_swarm/issues/250)) ([2982e2e](https://github.com/meridianlabs-ai/inspect_swarm/commit/2982e2e47b54a31100824a30a8a1d779dfad9979))


### Bug Fixes

* adapt to Inspect's limit ownership in 0.3.296 ([#265](https://github.com/meridianlabs-ai/inspect_swarm/issues/265)) ([cfad44a](https://github.com/meridianlabs-ai/inspect_swarm/commit/cfad44aa880b3ed74d4eef5ca5f4fac2dc047e1a))
* keep peer messages unread when asyncio cancels a member before injection ([#252](https://github.com/meridianlabs-ai/inspect_swarm/issues/252)) ([e63c51f](https://github.com/meridianlabs-ai/inspect_swarm/commit/e63c51f3acd9b7c8ab7762522899050fd44e89e7))
* raise the inspect-ai floor to 0.3.295 and drop the sample-first gate ([#249](https://github.com/meridianlabs-ai/inspect_swarm/issues/249)) ([a78d7d5](https://github.com/meridianlabs-ai/inspect_swarm/commit/a78d7d5dac5fb2f8604547a44748523be5fccd9b))

## [0.4.4](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.4.3...0.4.4) (2026-12-01)


### Bug Fixes

* accept raise_for_equal in member turn-limit checks ([#241](https://github.com/meridianlabs-ai/inspect_swarm/issues/241)) ([e1d8b65](https://github.com/meridianlabs-ai/inspect_swarm/commit/e1d8b6525cb279c8c90cba60d383c7b577aa803d))

## [0.4.3](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.4.2...0.4.3) (2026-11-20)


### Bug Fixes

* judge native compaction by the models the swarm used ([#224](https://github.com/meridianlabs-ai/inspect_swarm/issues/224)) ([5d8fa3b](https://github.com/meridianlabs-ai/inspect_swarm/commit/5d8fa3bdb182c17484496d8a8ebf2199ad6c52de))

## [0.4.2](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.4.1...0.4.2) (2026-11-18)


### Features

* Adding World Reports ([#214](https://github.com/meridianlabs-ai/inspect_swarm/issues/214)) ([7c1f2f7](https://github.com/meridianlabs-ai/inspect_swarm/commit/7c1f2f7cb9acf19f3ca2ec09a43e7a4dda4ea33c))

## [0.4.1](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.4.0...0.4.1) (2026-11-16)


### Features

* attempt_rows and select_at_k, comparing a swarm's answer with independent attempts ([#188](https://github.com/meridianlabs-ai/inspect_swarm/issues/188)) ([6701784](https://github.com/meridianlabs-ai/inspect_swarm/commit/6701784f19b47d91d3105db2198ddbd015347c3b))
* key and verify each answer of a persistent member ([#194](https://github.com/meridianlabs-ai/inspect_swarm/issues/194)) ([338b861](https://github.com/meridianlabs-ai/inspect_swarm/commit/338b861d46e62bbf11567dfb0fb61647907754c5))
* member_scores and baseline(), per-member scores for answer tasks ([#180](https://github.com/meridianlabs-ai/inspect_swarm/issues/180)) ([1b306c1](https://github.com/meridianlabs-ai/inspect_swarm/commit/1b306c15a285a3608685a1bfcedbf7aa0c8d012a))
* member_scores grades each member's artifact, with member_artifacts ([#183](https://github.com/meridianlabs-ai/inspect_swarm/issues/183)) ([9f6f21a](https://github.com/meridianlabs-ai/inspect_swarm/commit/9f6f21a2b724548dbdb9e0a9553fdae587db5e16))
* message and stop swarm members from inspect ctl ([#163](https://github.com/meridianlabs-ai/inspect_swarm/issues/163)) ([ca84b6f](https://github.com/meridianlabs-ai/inspect_swarm/commit/ca84b6fefa452478ff4802ed80601549ae8911c6))
* pause and resume swarm members from inspect ctl ([#186](https://github.com/meridianlabs-ai/inspect_swarm/issues/186)) ([72c7c94](https://github.com/meridianlabs-ai/inspect_swarm/commit/72c7c94155dce7fd848a941f1936ed5975760101))
* show a swarm as one agent in the log viewer ([#174](https://github.com/meridianlabs-ai/inspect_swarm/issues/174)) ([a5b4830](https://github.com/meridianlabs-ai/inspect_swarm/commit/a5b48308b777943ffe39212b86b59a48dde4d34d))
* stop members' leftover processes and count file owners under users isolation ([#178](https://github.com/meridianlabs-ai/inspect_swarm/issues/178)) ([9024c0f](https://github.com/meridianlabs-ai/inspect_swarm/commit/9024c0f257a5703735612a3e7344f3f95966d807))
* the final-answer chain, with verify and vote over the submissions ([#181](https://github.com/meridianlabs-ai/inspect_swarm/issues/181)) ([27b6b55](https://github.com/meridianlabs-ai/inspect_swarm/commit/27b6b55ac77c7b3e40199cfec8c8c9b4ef37880a))
* the synthesize final-answer mode ([#189](https://github.com/meridianlabs-ai/inspect_swarm/issues/189)) ([c533df5](https://github.com/meridianlabs-ai/inspect_swarm/commit/c533df50b66361598f65bfbe7a7df183aacc74a6))
* the topics channel ([#170](https://github.com/meridianlabs-ai/inspect_swarm/issues/170)) ([6cd39dc](https://github.com/meridianlabs-ai/inspect_swarm/commit/6cd39dca772c2ea247acd224e631ae0356b5eec4))


### Bug Fixes

* fail the sample on a member output the result record cannot hold ([#207](https://github.com/meridianlabs-ai/inspect_swarm/issues/207)) ([a8ad94b](https://github.com/meridianlabs-ai/inspect_swarm/commit/a8ad94bc5c6695ad9578a131e81a6dafdef49eb5))
* keep member text that begins with attachment:// or tc:// on the result record ([#204](https://github.com/meridianlabs-ai/inspect_swarm/issues/204)) ([452c52a](https://github.com/meridianlabs-ai/inspect_swarm/commit/452c52a5c237dc3e286a9ecfba15a149a85602da))
* stop bridged members as native ones, now that inspect_ai raises their limits ([#146](https://github.com/meridianlabs-ai/inspect_swarm/issues/146)) ([49a8c59](https://github.com/meridianlabs-ai/inspect_swarm/commit/49a8c5901d3cf1f51a3779e10b47003a16798062))

## [0.4.0](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.3.0...0.4.0) (2026-11-09)


### ⚠ BREAKING CHANGES

* write the swarm's evidence as CommunicationEvent and SwarmEvent ([#147](https://github.com/meridianlabs-ai/inspect_swarm/issues/147))

### Features

* a public bus API for channels with records ([#167](https://github.com/meridianlabs-ai/inspect_swarm/issues/167)) ([cf0fa56](https://github.com/meridianlabs-ai/inspect_swarm/commit/cf0fa561fabd3b52206a60e9e2011119ce531a05))
* Budget(derive=False) sets no caps of its own ([#165](https://github.com/meridianlabs-ai/inspect_swarm/issues/165)) ([06f37a8](https://github.com/meridianlabs-ai/inspect_swarm/commit/06f37a8dd50df2240cc741e802e39cdb890d4a99))
* channels report what their results depend on ([#143](https://github.com/meridianlabs-ai/inspect_swarm/issues/143)) ([9ac3bb8](https://github.com/meridianlabs-ai/inspect_swarm/commit/9ac3bb847ae5b32731a04c459f5f2cf9116ab9c4))
* hold a member at its turn boundaries with boundary callbacks ([#153](https://github.com/meridianlabs-ai/inspect_swarm/issues/153)) ([38faaa6](https://github.com/meridianlabs-ai/inspect_swarm/commit/38faaa6cb165cf2efe4cfbc6d7b06fa6b0d50e89))
* let a controller replace or leave out a member's preamble ([#166](https://github.com/meridianlabs-ai/inspect_swarm/issues/166)) ([8880be0](https://github.com/meridianlabs-ai/inspect_swarm/commit/8880be081111185632341969d39fe2ef3e9bff3a))
* persistent members, held idle after an answer and woken with new work ([#155](https://github.com/meridianlabs-ai/inspect_swarm/issues/155)) ([f2123fd](https://github.com/meridianlabs-ai/inspect_swarm/commit/f2123fd3e10534c4e36f5e5899041e67595ef1c6))
* tell the controller when an idle member has news (MemberNews) ([#157](https://github.com/meridianlabs-ai/inspect_swarm/issues/157)) ([8a33f37](https://github.com/meridianlabs-ai/inspect_swarm/commit/8a33f3769da753801172829bc580aeab5a161011))
* the critical path links what each channel reports it depends on ([#151](https://github.com/meridianlabs-ai/inspect_swarm/issues/151)) ([82b5f1f](https://github.com/meridianlabs-ai/inspect_swarm/commit/82b5f1fb28d5939e08614c8176fff491957fffb8))
* the swarm's channels for bridged members, swarm_bridged_tools() ([#142](https://github.com/meridianlabs-ai/inspect_swarm/issues/142)) ([f2a013a](https://github.com/meridianlabs-ai/inspect_swarm/commit/f2a013a72314d5694966e196ea9398c63af16dcb))
* write the swarm's evidence as CommunicationEvent and SwarmEvent ([#147](https://github.com/meridianlabs-ai/inspect_swarm/issues/147)) ([968ed3f](https://github.com/meridianlabs-ai/inspect_swarm/commit/968ed3f61485c38ef63a2558b4b955a5bbfcae65))


### Bug Fixes

* charge the sample's cost limit once per call with inspect-ai 0.3.288 ([#171](https://github.com/meridianlabs-ai/inspect_swarm/issues/171)) ([4ec4998](https://github.com/meridianlabs-ai/inspect_swarm/commit/4ec4998743d1c5f7f907a058fbdc9e6d54c71f33))

## [0.3.0](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.2.1...0.3.0) (2026-10-30)


### ⚠ BREAKING CHANGES

* the swarm's result record moves from the sample store to the transcript ([#135](https://github.com/meridianlabs-ai/inspect_swarm/issues/135))

### Features

* direct messages between members, the messages channel ([#130](https://github.com/meridianlabs-ai/inspect_swarm/issues/130)) ([fb7e2b1](https://github.com/meridianlabs-ai/inspect_swarm/commit/fb7e2b1d0335d92c0f5f6e3a623d415a2dd0e7d7))
* members that choose their own names ([#113](https://github.com/meridianlabs-ai/inspect_swarm/issues/113)) ([a2270b0](https://github.com/meridianlabs-ai/inspect_swarm/commit/a2270b0959369fa81a7bf36e6a122bb707980d3d))
* the dependency-linked critical path, critical_steps_to_answer ([#127](https://github.com/meridianlabs-ai/inspect_swarm/issues/127)) ([33bf17b](https://github.com/meridianlabs-ai/inspect_swarm/commit/33bf17baea37b7793e96d9d983bff46da6e40005))
* the swarm's result record moves from the sample store to the transcript ([#135](https://github.com/meridianlabs-ai/inspect_swarm/issues/135)) ([807e0cd](https://github.com/meridianlabs-ai/inspect_swarm/commit/807e0cd2bb72d6e1c777bb8c1f463547afe14a5d))


### Bug Fixes

* keep board-file links on waits that also reach messages ([#137](https://github.com/meridianlabs-ai/inspect_swarm/issues/137)) ([3d979b4](https://github.com/meridianlabs-ai/inspect_swarm/commit/3d979b455c2e9676f17db08c21e193c506867234))

## [0.2.1](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.2.0...0.2.1) (2026-10-28)


### Features

* raise shared_memory's default size limits ([#110](https://github.com/meridianlabs-ai/inspect_swarm/issues/110)) ([114cf7a](https://github.com/meridianlabs-ai/inspect_swarm/commit/114cf7a4c3574546da7d1bbbffd28bb029cadce5))
* the changes command names every changed file ([#109](https://github.com/meridianlabs-ai/inspect_swarm/issues/109)) ([f84ee01](https://github.com/meridianlabs-ai/inspect_swarm/commit/f84ee01bc37ce52ee73a65f1903a851f06989e0d))
* the shared memory preamble puts tool names, paths and ids in markdown backticks ([#99](https://github.com/meridianlabs-ai/inspect_swarm/issues/99)) ([ab8bd2c](https://github.com/meridianlabs-ai/inspect_swarm/commit/ab8bd2c008231a72351e60fd74f5530f32cab2d0))

## [0.2.0](https://github.com/meridianlabs-ai/inspect_swarm/compare/0.1.0...0.2.0) (2026-10-27)


### ⚠ BREAKING CHANGES

* remove swarm notices; members learn of shared memory changes from tools ([#106](https://github.com/meridianlabs-ai/inspect_swarm/issues/106))

### Features

* new `changes` command in `shared_memory` reports changed files without listing the board ([#96](https://github.com/meridianlabs-ai/inspect_swarm/issues/96)) ([f56b83e](https://github.com/meridianlabs-ai/inspect_swarm/commit/f56b83e10a7349ab923af3635ccc4d916949dc29))
* remove swarm notices; members learn of shared memory changes from tools ([#106](https://github.com/meridianlabs-ai/inspect_swarm/issues/106)) ([aa9ec88](https://github.com/meridianlabs-ai/inspect_swarm/commit/aa9ec882cbbb3eda8ef8c7923214bbde4eecac6c))
* shared memory accepts text that looks like a fence, and the docs say peer text has no protection ([#105](https://github.com/meridianlabs-ai/inspect_swarm/issues/105)) ([b5ae470](https://github.com/meridianlabs-ai/inspect_swarm/commit/b5ae470502e2356a5392e50deb5c052f97a56c14))
* shared memory drops the repeated not-instructions headers ([#83](https://github.com/meridianlabs-ai/inspect_swarm/issues/83)) ([ce481c6](https://github.com/meridianlabs-ai/inspect_swarm/commit/ce481c6a781e7db4cf003eb4fbe76394f443fdbd))
* shared memory fences drop the record and line-range attributes ([#86](https://github.com/meridianlabs-ai/inspect_swarm/issues/86)) ([2d341af](https://github.com/meridianlabs-ai/inspect_swarm/commit/2d341afb55c6c5326301f305fc00c2a66250e190))
* shared memory fences name the last writer as last_writer ([#89](https://github.com/meridianlabs-ai/inspect_swarm/issues/89)) ([2b8c740](https://github.com/meridianlabs-ai/inspect_swarm/commit/2b8c7404a531f21eab2d040bacc37beeb81e4b42))
* shared memory has no upper bounds, and Inspect truncates its tools' results ([#93](https://github.com/meridianlabs-ai/inspect_swarm/issues/93)) ([4f0657c](https://github.com/meridianlabs-ai/inspect_swarm/commit/4f0657c8cdab41e3d4744728c79a043770a05a58))
* shared memory views and waits take a file id as file_id ([#90](https://github.com/meridianlabs-ai/inspect_swarm/issues/90)) ([d9092e5](https://github.com/meridianlabs-ai/inspect_swarm/commit/d9092e50a67a4810875d25a7ceb6afe2a38eacba))
* swarm notices put tool calls in markdown backticks ([#94](https://github.com/meridianlabs-ai/inspect_swarm/issues/94)) ([0701835](https://github.com/meridianlabs-ai/inspect_swarm/commit/070183577877dae13b254f7e280b2f46b92a210f))
* swarm notices start with [Automatic swarm notice] ([#98](https://github.com/meridianlabs-ai/inspect_swarm/issues/98)) ([cbe8b26](https://github.com/meridianlabs-ai/inspect_swarm/commit/cbe8b264b5486952cfdbc3a297fa03ee6b811c65))


### Bug Fixes

* shared memory listings line up their columns when file ids, versions or writers differ in length ([#97](https://github.com/meridianlabs-ai/inspect_swarm/issues/97)) ([6345c82](https://github.com/meridianlabs-ai/inspect_swarm/commit/6345c82ea8ca1cca956ebc4612a610fddb59e491))
* validate member limit dicts ([#88](https://github.com/meridianlabs-ai/inspect_swarm/issues/88)) ([fff3c7e](https://github.com/meridianlabs-ai/inspect_swarm/commit/fff3c7ee88be70a05b5d72531db072c7ac8b452b))

## 0.1.0 (2026-10-23)


### Features

* an agent-raised custom limit ends only that member ([#44](https://github.com/meridianlabs-ai/inspect_swarm/issues/44)) ([760deee](https://github.com/meridianlabs-ai/inspect_swarm/commit/760deee5c4d423ef504679eba9761a5a5af18915))
* an unsubmitted status for members that stop on a content filter or length limit ([#39](https://github.com/meridianlabs-ai/inspect_swarm/issues/39)) ([a4748b4](https://github.com/meridianlabs-ai/inspect_swarm/commit/a4748b4804e88c5687662fbe6015189c4d205d9c))
* background deepagent members ([#50](https://github.com/meridianlabs-ai/inspect_swarm/issues/50)) ([c707e4a](https://github.com/meridianlabs-ai/inspect_swarm/commit/c707e4acbb18062deef9932ea49245485367ea1b))
* bind swarm tools to a member's loop, with channel reach for its subagents ([#42](https://github.com/meridianlabs-ai/inspect_swarm/issues/42)) ([3d6614b](https://github.com/meridianlabs-ai/inspect_swarm/commit/3d6614bde493ae12fe2036a30811db62fd4a59ac))
* budget splits across swarm members ([#30](https://github.com/meridianlabs-ai/inspect_swarm/issues/30)) ([dd7307b](https://github.com/meridianlabs-ai/inspect_swarm/commit/dd7307bed580c523b879d6f8e6f2657111c673f2))
* choose the swarm's answer separately from when it stops: first, last or the controller's choice ([#71](https://github.com/meridianlabs-ai/inspect_swarm/issues/71)) ([80a18d6](https://github.com/meridianlabs-ai/inspect_swarm/commit/80a18d688f0480689a6941f4bc27c746bcf51001))
* export the swarm ledger's models from inspect_swarm.analysis ([#55](https://github.com/meridianlabs-ai/inspect_swarm/issues/55)) ([9da50f6](https://github.com/meridianlabs-ai/inspect_swarm/commit/9da50f6e7110d66eeb02ad7c4855749524db187a))
* filesystem(shared_volume=True) for per-member sandboxes ([#54](https://github.com/meridianlabs-ai/inspect_swarm/issues/54)) ([5cfbbb5](https://github.com/meridianlabs-ai/inspect_swarm/commit/5cfbbb5762cbb7eed3b4dc7cd24128ca4d70f44b))
* finalise under the final meter and record what ended the swarm ([#38](https://github.com/meridianlabs-ai/inspect_swarm/issues/38)) ([113f970](https://github.com/meridianlabs-ai/inspect_swarm/commit/113f970465d65392ee8ddbbe204ddcc281fb1c69))
* gate checks as per-member metrics ([#47](https://github.com/meridianlabs-ai/inspect_swarm/issues/47)) ([36ff35f](https://github.com/meridianlabs-ai/inspect_swarm/commit/36ff35ff01c308a7eb9557559e5a1232581328c8))
* leaderless stops the other members at the first submission ([#65](https://github.com/meridianlabs-ai/inspect_swarm/issues/65)) ([1fc0a5e](https://github.com/meridianlabs-ai/inspect_swarm/commit/1fc0a5e6f18b475a4697e36b0bc717d75f91b397))
* members can see the swarm budget that will stop them ([#45](https://github.com/meridianlabs-ai/inspect_swarm/issues/45)) ([e80345f](https://github.com/meridianlabs-ai/inspect_swarm/commit/e80345f44e788d71f414715fd39ea6fb4383ff20))
* no store events inside the swarm ([#46](https://github.com/meridianlabs-ai/inspect_swarm/issues/46)) ([657b132](https://github.com/meridianlabs-ai/inspect_swarm/commit/657b1320b51c5a6e117a13abfaa5d49e7ee04cb6))
* notices for swarm members ([#60](https://github.com/meridianlabs-ai/inspect_swarm/issues/60)) ([bc6056e](https://github.com/meridianlabs-ai/inspect_swarm/commit/bc6056e805c5b0176fb844ca12652f1e5c31261a))
* per-member sandboxes ([#48](https://github.com/meridianlabs-ai/inspect_swarm/issues/48)) ([6e5027b](https://github.com/meridianlabs-ai/inspect_swarm/commit/6e5027b85e207478ecdd1ce5dfcd6b49811b2c15))
* per-member timelines, swarm metrics and harness-validity checks ([#41](https://github.com/meridianlabs-ai/inspect_swarm/issues/41)) ([1d1859b](https://github.com/meridianlabs-ai/inspect_swarm/commit/1d1859bb0b93871dcdb7c5b2bfb9762bfa649ada))
* shared_memory append command that needs no prior view ([#69](https://github.com/meridianlabs-ai/inspect_swarm/issues/69)) ([78aaa71](https://github.com/meridianlabs-ai/inspect_swarm/commit/78aaa714b72e4b64668eedb07b97dde9e27242ee))
* steps-to-answer and longest-member-steps metrics for leaderless swarms ([#43](https://github.com/meridianlabs-ai/inspect_swarm/issues/43)) ([f9eeb66](https://github.com/meridianlabs-ai/inspect_swarm/commit/f9eeb66fda5ccc5413037fad039eeae5d5a6c151))
* swarm budget and limit nodes ([#17](https://github.com/meridianlabs-ai/inspect_swarm/issues/17)) ([8959584](https://github.com/meridianlabs-ai/inspect_swarm/commit/89595846d0a901d53b540d4f94c8c425c9fa6227))
* swarm controller and channel registry plumbing ([#19](https://github.com/meridianlabs-ai/inspect_swarm/issues/19)) ([290f562](https://github.com/meridianlabs-ai/inspect_swarm/commit/290f562f543d18754f1e92da6b417b29eef2dff5))
* swarm runtime core: controller surface, members and stopping ([#27](https://github.com/meridianlabs-ai/inspect_swarm/issues/27)) ([e44a671](https://github.com/meridianlabs-ai/inspect_swarm/commit/e44a671055cd263e1c92efde5271fdbf28c74271))
* swarm_wait, waiting for other members ([#62](https://github.com/meridianlabs-ai/inspect_swarm/issues/62)) ([16ae04c](https://github.com/meridianlabs-ai/inspect_swarm/commit/16ae04cd450d8969c338d3d231bf442e01b8b45d))
* SwarmColumns, swarm cost and ledger columns for samples_df() ([#40](https://github.com/meridianlabs-ai/inspect_swarm/issues/40)) ([a5d8f86](https://github.com/meridianlabs-ai/inspect_swarm/commit/a5d8f86c3f22f7b06e9a183f0e4ef320e767ad6a))
* the shared-memory channel ([#49](https://github.com/meridianlabs-ai/inspect_swarm/issues/49)) ([0d3cdf4](https://github.com/meridianlabs-ai/inspect_swarm/commit/0d3cdf4dc1f9b464ef77f0f31d920fb55943c7ec))
* the swarm's communication bus ([#33](https://github.com/meridianlabs-ai/inspect_swarm/issues/33)) ([e00718d](https://github.com/meridianlabs-ai/inspect_swarm/commit/e00718dcf2f0aab82927c770216c8770d2acadea))
* the swarm's result record and the `first` answer ([#31](https://github.com/meridianlabs-ai/inspect_swarm/issues/31)) ([732ccc1](https://github.com/meridianlabs-ai/inspect_swarm/commit/732ccc13cd1f510e8bc810eb022735912e05d727))
* the swarm's usage ledger ([#32](https://github.com/meridianlabs-ai/inspect_swarm/issues/32)) ([0ac8d33](https://github.com/meridianlabs-ai/inspect_swarm/commit/0ac8d33f86dfa6b4550735eedd1051e221b34db4))
