# Plugin host rebases

Base `1e0bd1f3201006add10dbed91b8262a9b6e18f98` from dev/plugin-host-v2. Apply each patch separately to a clean checkout of this base with git apply --index. Each patch is independent.

| PR | Published head | Local candidate |
|---|---|---|
| #1661 | `be24c034fb90e2ee97a4ee20762881d395c6b7b0` | `5919d366ba30448a41831943b67a5fd59c20d08c` |
| #1687 | `ad389a512ae42b10050a52eeb67b4d82bbdaf87b` | `a764c48afb615500f6082e36c4071bc7dc9767c9` |
| #1689 | `77c40962acd2385effd46ad584d6febfba1a5e8b` | `3d58187833eb9c68fbe298a3700d963d8d00767f` |
| #1728 | `9aeca7ff5dd5e448567c2251b63a9e6b9b7fea3f` | `676686103114147cc40eb33274465f32abf6598d` |
| #1730 | `b48cd81bb7e4083d8019da75bddb8c3041d1824e` | `c646780df01ac96f8502da566e38411250f43ecb` |
| #1733 | `3c70af304f543529c96b9b766080f8f28a237337` | `6fbe9164dddbb0a574ac812c6338deee4d557ea0` |

## Overlapping changes

The lifecycle lock from #1741 (60c32054) and queue limit from #1701 (21faa797) cover parts of #1730 and #1733. The latter commit also centralizes the report reads. #1705 (a37675f0) supplies the orchestration plugin for #1661. #1777 (1e0bd1f3) supplies lazy fleet views for #1687 and #1728. The restart guard and secret handling in #1728 remain distinct.
