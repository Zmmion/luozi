---
license: other
license_name: other
language:
- en
base_model:
- Qwen/Qwen2.5-VL-3B-Instruct
pipeline_tag: image-text-to-text
library_name: transformers
tags:
- multimodal
- action
- agent
- pytorch
---
# **Holo1.5: Foundational Models for Computer Use Agents**
[![GitHub](https://img.shields.io/badge/Holo_1.5_Cookbook-100000?style=for-the-badge&logo=github&logoColor=white)](https://github.com/hcompai/hai-cookbook/blob/main/holo1_5/holo_1_5_quickstart.ipynb)
[![Space](https://img.shields.io/badge/Hugging_Face_Space-FFD21E?style=for-the-badge&logo=huggingface&logoColor=000)](https://huggingface.co/spaces/Hcompany/Holo1.5-Navigation)
## **Model Description**

Computer Use (CU) agents are AI systems that can interact with real applications—web, desktop, and mobile—on behalf of a user. They can navigate interfaces, manipulate elements, and answer questions about content, enabling powerful automation and productivity tools. CU agents are becoming increasingly important as they allow humans to delegate complex digital tasks safely and efficiently.

Our **Holo1.5** series provides state-of-the-art foundational models for building such agents. Holo1.5 models excel at **user interface (UI) localization** and **UI-based question answering (QA)** across web, computer, and mobile environments, with strong performance on benchmarks including [Screenspot-V2](https://huggingface.co/datasets/HongxinLi/ScreenSpot_v2), [Screenspot-Pro](https://huggingface.co/datasets/likaixin/ScreenSpot-Pro), [GroundUI-Web](https://huggingface.co/datasets/agent-studio/GroundUI-1K), [Showdown](https://github.com/generalagents/showdown), and our newly introduced [WebClick](https://huggingface.co/datasets/Hcompany/WebClick).

The Holo1.5 family comes in **three model sizes** to fit different deployment needs:

- **3B:** inherits its license from Qwen
- **7B:** fully open under Apache 2.0
- **72B:** research-only license (non-commercial). For commercial use, please contact us.

These models are designed to provide reliable, accurate, and efficient foundations for next-generation CU agents, like Surfer-H, enabling them to manipulate real applications with unprecedented capability.

- **Developed by:** [**H Company**](https://www.hcompany.ai/)
- **Model type:** VLM for Computer Use agents
- **Fine-tuned from model:** Qwen/Qwen2.5-VL-3B-Instruct
- **Blog Post:** https://www.hcompany.ai/blog/holo-1-5
- **License:** Qwen Research License

## Training strategy

Our models are trained using high-quality proprietary data for UI understanding and action prediction, following a multi-stage training pipeline. The training dataset is a carefully curated mix of open-source datasets, large-scale synthetic data, and human-annotated samples.

Training proceeds in two stages: large-scale supervised fine-tuning, followed by online reinforcement learning (GRPO). The resulting Holo1.5 models are natively high-resolution (up to 3840 × 2160 pixels), capable of interpreting UIs and performing actions on large, complex screens with accuracy and efficiency.

## **Results**

### **Holo1.5: SOTA UI Localization**

UI Localization refers to an agent’s ability to find the exact positions of elements on a user interface (buttons, text boxes, images, etc.). This capability is essential for Computer Use (CU) agents because, to interact with an application—click a button, fill out a form, or read information—the agent must know where elements are located on the screen.

Our Holo1.5 models were evaluated on several standard UI localization benchmarks ([Screenspot-V2](https://huggingface.co/datasets/HongxinLi/ScreenSpot_v2), [Screenspot-Pro](https://huggingface.co/datasets/likaixin/ScreenSpot-Pro), [GroundUI-Web](https://huggingface.co/datasets/agent-studio/GroundUI-1K), [Showdown](https://github.com/generalagents/showdown), and our newly introduced [WebClick](https://huggingface.co/datasets/Hcompany/WebClick)) to measure how accurately they can predict these coordinates.

The results:

- Our 7B and 72B models outperform all previous models, achieving an average 4.5% improvement in localization accuracy.
- Our 3B model, while smaller, remains competitive with previous 7B models, demonstrating strong capabilities even with fewer resources.

These results establish a new Pareto frontier in open-source UI localization: the best trade-off yet between model size and localization accuracy, setting a new standard for CU agents.

<p align="center"><img width=800 src="https://assets.hcompanyprod.fr/loc_pareto.png"/><em>Pareto frontier of UI Localization accuracy versus Model size</em></p>

<p align="center"><img width=1000 src="https://assets.hcompanyprod.fr/loc_chart.png"/><em>Accuracy of our and competitors' models on UI Localization benchmarks.</em></p>

|  | WebClick | Showdown | ScreenSpot-v2 | ScreenSpot-Pro | Ground-UI-1K | OSWorld-G | Average |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Holo1.5-3B | 81.45 | 67.50 | 91.66 | 51.49 | 83.20 | 61.57 | 72.81 |
| Holo1.5-7B | 90.24 | 72.17 | 93.31 | 57.94 | 84.00 | 66.27 | 77.32 |
| Holo1.5-72B | 92.43 | **76.84** | 94.41 | **63.25** | 84.50 | **71.80** | **80.54** |
| Qwen2.5-VL-3B | 71.20 | *50.30* | *80.00* | *29.30* | 76.40 | 34.31 | 56.92 |
| Qwen2.5-VL-7B | 76.51 | *52.00* | *85.60* | *29.00* | 80.70 | 40.59 | 60.73 |
| Qwen2.5-VL-72B | 88.29 | *41.00* | *93.30* | *55.60* | **85.40** | 61.96 | 70.93 |
| UI-TARS-1.5-7B | 86.10 | *58.00* | *94.00* | *39.00* | 84.20 | 61.40 | 70.45 |
| Holo1-7B | 84.04 | 64.27 | 89.85 | 26.06 | 78.50 | 47.25 | 65.00 |
| Holo1-3B | 79.35 | 59.96 | 88.91 | 23.66 | 74.75 | 42.16 | 61.47 |
| UI-Venus-7B | 84.44 | 67.32 | *94.10* | *50.80* | 82.30 | *58.80* | 72.96 |
| UI-Venus-72B | 77.00 | 75.58 | ***95.30*** | *61.90* | 75.50 | 70.40 | 75.95 |
| Sonnet 4 | **93.00** | 72.00 | 93.00 | 19.10 | 84.00 | 59.60 | 70.12 |

Table 1: Localization benchmark scores for leading models. Bold values show state-of-the-art performance, scores in italic were obtained from previously reported sources and scores in non-italic were reproduced in-house

### Holo1.5: SOTA Screen Content Understanding via Question Answering

While precise localization is essential for GUI agents, it is equally important for models to comprehend the structure and functionality of user interfaces to interact with them effectively. To evaluate these capabilities, we tested our Holo1.5 models on several GUI-focused question answering (QA) benchmarks, including [ScreenQA Short](https://github.com/google-research-datasets/screen_qa), [ScreenQA Complex](https://github.com/google-research-datasets/screen_qa), [VisualWebBench](https://huggingface.co/datasets/visualwebbench/VisualWebBench), and [WebSRC](https://x-lance.github.io/WebSRC/). These benchmarks measure the models’ ability to understand and reason about UIs, ensuring they can perform tasks accurately across diverse applications.

<p align="center"><img width=800 src="https://assets.hcompanyprod.fr/qa_pareto.png"/><em>Pareto Frontier of UI Question Answering Performance versus Model size</em></p>

<p align="center"><img width=1000 src="https://assets.hcompanyprod.fr/qa_chart.png"/><em>UI Understanding and Visual Question Answering performance</em></p>


|  | VisualWebBench | WebSRC | ScreenQAShort | ScreenQAComplex | Average |
| --- | --- | --- | --- | --- | --- |
| Holo1.5-3B | 78.50 | 94.80 | 87.90 | 81.40 | 85.65 |
| Holo1.5-7B | 82.60 | 95.90 | 91.00 | 83.20 | 88.17 |
| Holo1.5-72B | **83.80** | **97.20** | **91.90** | **87.10** | **90.00** |
| Qwen2.5-VL-3B | 58.00 | 93.00 | 86.00 | 76.00 | 78.25 |
| Qwen2.5-VL-7B | 69.00 | 95.00 | 87.00 | 81.10 | 83.02 |
| Qwen2.5-VL-72B | 76.30 | 97.00 | 87.90 | 83.20 | 86.10 |
| UI-TARS-1.5-7B | 79.70 | 92.90 | 88.70 | 79.20 | 85.12 |
| Holo1-3B | 54.10 | 93.90 | 78.30 | 53.50 | 69.95 |
| Holo1-7B | 38.10 | 95.30 | 83.30 | 65.10 | 70.45 |
| UI-Venus-7B | 60.90 | 96.60 | 86.30 | 82.30 | 81.52 |
| UI-Venus-72B | 74.10 | 96.70 | 88.60 | 83.30 | 85.67 |
| Claude-Sonnet-4 | 58.90 | 96.00 | 87.00 | 75.70 | 79.40 |

Table 2: Screen content QA benchmark scores for leading models. Bold values show state-of-the-art performance

Holo1.5 models show impressive capabilities in GUI QA tasks by improving on state-of-the-art models by 3.9%. This demonstrates strong visual perception capabilities in web and desktop environments, which is crucial for computer-use agents

## Demo 

Watch a demo of how to prompt the model in a computer use setting:


<p align="center">
    <video controls width="720">
      <source src="https://assets.hcompanyprod.fr/demo_video.mp4" type="video/mp4">
    </video>
<p>

The demo is also live on our Hugging Face [Space](https://huggingface.co/spaces/Hcompany/Holo1.5-Navigation).


## Next steps

Our goal is to build cost-efficient and reliable computer use agents. With the release of Holo1.5, we take an important step toward fostering trust and adoption of this technology.

This milestone is only the beginning—over the coming weeks, we will be unveiling new tools and agents powered by Holo models.

Stay tuned—we’re just getting started!

## Citation 

```bibtex
@misc{hai2025holo15modelfamily,
      title={Holo1.5 - Open Foundation Models for Computer Use Agents}, 
      author={H Company},
      year={2025},
      url={https://huggingface.co/collections/Hcompany/holo15-68c1a5736e8583a309d23d9b}, 
}
```