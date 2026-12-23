# Free GPU services

Checked on 2026-12-22. Free tiers change often, so treat this as a snapshot. Where a source is a blog rather
than the provider, the entry says so or the link shows it.

The "In UCI" column says how a service is reached: an adapter of its own, the generic SSH adapter (rent or
receive a machine there, then add it to the config), or not driven at all.


## Free and renewing

| Service | Allowance | Hardware | What it needs | In UCI |
|---|---|---|---|---|
| Kaggle Notebooks | 30 GPU h + 20 TPU h per week; 12 h per run | 2x T4 16 GB, TPU v5e-8 | Phone check, no card | adapter: kaggle |
| Google Colab | Not published; up to 12 h per run | T4, sometimes TPU | Google account, no card | adapter: colab |
| Modal | $30 credit per month (about 38 h of T4 as UCI runs it) | T4 to B200 | A card may be asked for; use past the credit is billed | adapter: modal |
| Lightning AI | 1 free CPU Studio; free GPU credit varies and sources disagree | T4, L4, L40S, H200 | Phone check, no card | adapter: lightning (untested) |
| Hugging Face ZeroGPU | 5 GPU min per day; 2 hosted Spaces | RTX PRO 6000 slice, 48 GB | Verified email, account over 30 days old | not driven |
| Paperspace Gradient | Free notebooks, 6 h per session, often queued | M4000 8 GB | Account | not driven |
| Databricks Free Edition | GPU access unclear | Unspecified | LinkedIn check raises limits | not driven |
| Saturn Cloud | Hosted Free plan; hours no longer published | T4 class | Account | not driven |

- **Kaggle Notebooks**: Quota read live from the account with `kaggle quota`. Source: [kaggle.com](https://www.kaggle.com/docs/notebooks), [github.com](https://github.com/Kaggle/kaggle-cli/blob/main/docs/kernels.md)
- **Google Colab**: Limits vary with usage. Free runtimes may be ended for SSH-style remote control or distributed workers. Source: [research.google.com](https://research.google.com/colaboratory/faq.html), [github.com](https://github.com/googlecolab/google-colab-cli)
- **Modal**: UCI reads real spend and refuses jobs that could exceed the credit. Source: [modal.com](https://modal.com/pricing)
- **Lightning AI**: Put the balance your account shows into free_usd to let UCI use it. Source: [lightning.ai](https://lightning.ai/pricing), [lightning.ai](https://lightning.ai/docs/platform/overview/faq/billing)
- **Hugging Face ZeroGPU**: Only works inside Gradio Spaces, so it suits demos rather than jobs. Source: [huggingface.co](https://huggingface.co/docs/hub/spaces-zerogpu)
- **Paperspace Gradient**: Old GPU, and one source says free machines are almost never available. Source: [gpuperhour.com](https://gpuperhour.com/blog/free-cloud-gpus-and-credits)
- **Databricks Free Edition**: Official limits page rules out GPU serving; a blog reports limited GPU use since June 2026. Source: [docs.databricks.com](https://docs.databricks.com/aws/en/getting-started/free-edition-limitations)
- **Saturn Cloud**: No current allowance could be confirmed. Source: [saturncloud.io](https://saturncloud.io/plans/hosted/)

## Free or subsidised, by application

| Service | Allowance | Hardware | What it needs | In UCI |
|---|---|---|---|---|
| AMD AI Developer Program | Credits on approval; expire 30 days after activation | AMD Instinct (ROCm) | Application | via ssh |
| IndiaAI Compute Portal | Subsidised, up to about 40% off; not free | H100 and others | Government ID sign-in and project review | via ssh |
| Modal academic credits | Up to $10,000 | T4 to B200 | Graduate students, labs and researchers | adapter: modal |
| Google TPU Research Cloud | About 30 days of TPU time (unconfirmed) | TPU | Research application | via ssh |

- **AMD AI Developer Program**: ROCm, not CUDA. Source: [amd.com](https://www.amd.com/en/developer/resources/technical-articles/2026/how-to-claim-amd-cloud-credits.html)
- **IndiaAI Compute Portal**: Student AI projects can apply; nothing is reserved for students. Source: [compute.indiaai.gov.in](https://compute.indiaai.gov.in/)
- **Modal academic credits**: Raise free_usd in the config after approval. Source: [modal.com](https://modal.com/pricing)
- **Google TPU Research Cloud**: One secondary source only. Source: [amitpandeytiktok.github.io](https://amitpandeytiktok.github.io/awesome-free-compute-2026/compute.html)

## One-time trial credit

| Service | Allowance | Hardware | What it needs | In UCI |
|---|---|---|---|---|
| Azure for Students | $100 for 12 months; GPU use unconfirmed | - | Student email, no card | via ssh |
| Google Cloud trial | $300 for 90 days, but no GPUs until you upgrade to paid | - | Card | via ssh |
| AWS free plan | Up to $200 for 6 months; GPU quota starts at 0 | - | Card | via ssh |

- **Azure for Students**: Source: [gpuperhour.com](https://gpuperhour.com/blog/free-cloud-gpus-and-credits)
- **Google Cloud trial**: Source: [fastero.com](https://fastero.com/blog/free-gpu)
- **AWS free plan**: Source: [fastero.com](https://fastero.com/blog/free-gpu)

## Often listed as free, but paid

| Service | Allowance | Hardware | What it needs | In UCI |
|---|---|---|---|---|
| Hugging Face Jobs | None free; needs a positive credit balance | T4 to A100 | Card or PRO plan | not driven |
| Beam | $20 of use inside a $20 per month plan | RTX 4090, H100 | Card | not driven |

- **Hugging Face Jobs**: Source: [huggingface.co](https://huggingface.co/docs/hub/jobs-pricing)
- **Beam**: Older lists still mention a free tier. Source: [beam.cloud](https://www.beam.cloud/pricing)

## Closed to new users

| Service | Allowance | Hardware | What it needs | In UCI |
|---|---|---|---|---|
| SageMaker Studio Lab | 4 GPU h per day, existing accounts only | 1 GPU | Closed to new users since 30 July 2026 | not driven |

- **SageMaker Studio Lab**: Source: [docs.aws.amazon.com](https://docs.aws.amazon.com/sagemaker/latest/dg/studio-lab-availability-change.html)

## Where sources disagreed

- **Lightning AI**: one list says 15 free credits a month, a price tracker says a one-time grant, another says no free
  GPU at all. The official docs only promise "complimentary credits" for eligible users. UCI therefore assumes zero
  until you enter the balance your account shows.
- **Kaggle GPUs**: older lists still show the P100. One report says it was retired on 15 September 2026, and it is
  missing from Kaggle's own accelerator list, so UCI only requests the T4 pair.
- **Modal**: the pricing page advertises $30 of monthly credit without mentioning a card. In a test on 22 December
  2026, an account without a payment method could run CPU jobs but was refused a T4.
- **Paperspace**: some sources list the free M4000 as available, another as almost never available.

Not researched to a firm answer: Alibaba ModelScope, Baidu AI Studio, Cerebrium and Baseten sign-up credits.
