# Supervisor and ORB

[Compare the sketches](comparison.svg) · [Download and open the offline prototype](index.html)

| Layout | Desktop sketch | Phone sketch | Desktop capture | Phone capture |
| --- | --- | --- | --- | --- |
| A · Reading column | [1440](A-1440.svg) | [390](A-390.svg) | [1440](A-1440.png) | [390](A-390.png) |
| B · Margin notes | [1440](B-1440.svg) | [390](B-390.svg) | [1440](B-1440.png) | [390](B-390.png) |
| C · Latest exchange | [1440](C-1440.svg) | [390](C-390.svg) | [1440](C-1440.png) | [390](C-390.png) |

A keeps the whole exchange in a centered column. Shaded owner messages make turns easy to distinguish but use more vertical space on phones.

B puts speakers and times in a separate margin for quick scanning. On phones the labels move above each message and a vertical rule marks each turn.

C keeps the latest question and answer near the composer. Earlier messages take one extra tap to read on either device.

The Bridge opens a sample canvas alongside Super on desktop and replaces the conversation on phones. Return restores focus mode. Screen shows the latest card. Delete clears the simulated exchange after confirmation. Try the green ORB to submit a message or the sample prompt, then the red square to stop.

## Decision 423ei43h

**Selected: Option C (Latest exchange).** Keeping the latest question and answer beside the centered composer helps the owner focus on the current exchange. Option A’s shaded owner messages are an optional styling detail.

**Delete** asks for confirmation. Confirming clears the conversation. Canceling keeps all messages.

No design revisions are needed. Production implementation belongs to a separate thread.

## Earlier staging sketches

[Earlier comparison](staging-comparison.svg) · [Earlier prototype](prototype.html)

The earlier sketches and captures use filenames without a hyphen, such as A1440.svg. The table above links to the set used for the decision.
