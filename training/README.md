# Training

Notebooks and results for the QueryCam object detector (Model A). The notebooks run on Google Colab and read and write their data on Google Drive.

## Notebooks (run in this order)

Run order: 01, 02, the first part of 03 (dataset), 04 (training), then the later cells of 03 and 01 (export and evaluation).

| Notebook | What it does |
|---|---|
| `notebooks/01_dataset_coco.ipynb` | Builds the COCO part of the dataset: downloads the target classes, converts them to YOLO format and checks box counts. Its last cells run after notebook 04: evaluation and confidence-threshold runs on the trained weights. |
| `notebooks/02_cctv_frames.ipynb` | Extracts frames from our CCTV clips, makes first-guess boxes, adds the helmet and MIO-TCD traffic data and the guns set, then audits and zips the merged dataset. |
| `notebooks/03_knife_experiment.ipynb` | Adds COCO knife images to the merged set (experiment). Its later cells run after notebook 04: they load best.pt from the training run folder, export the ONNX model and run the per-set evaluation that wrote `eval_modelA.csv`. |
| `notebooks/04_train_yolo11n.ipynb` | Unzips the merged set, writes the dataset yaml files, fine-tunes YOLO11n and scores `best.pt` per class. |
| `notebooks/05_modelb_sources.ipynb` | Model B: downloads FiDaSS, Monash Guns and the Roboflow weapon set, and keeps the small-box CCTV subsets. |
| `notebooks/06_modelb_build.ipynb` | Model B: builds the YOLO dataset (FiDaSS, Seville, Monash for training only) and adds YOLO11x pseudo-labels for unlabelled classes. Its last cells apply the label review and convert to the 8 final classes. |
| `notebooks/07_modelb_cctv_sources.ipynb` | Model B: adds traffic cameras (MIO-TCD), Bengaluru city cameras (UVH-26) and security cameras (MEVA), with the bag label review. |
| `notebooks/08_modelb_merge.ipynb` | Model B: merges all sources into the final 8-class dataset, with whole cameras held out for validation and test. |

## Training setup (Model A)

- Model: YOLO11n, started from the COCO pretrained weights
- 50 epochs, batch 32, image size 640, seed 0
- Hardware: Google Colab T4
- Best epoch: 39
- Full settings are in `results/model_a/args.yaml`

## Export

Export is done in the later cells of notebook 03, after training in notebook 04.

- Format: ONNX, opset 12, static 640x640 input
- Used by the app as `core/models/yolo11n_querycam_640.onnx`

## Classes

11 classes, same order as `config.PIPELINE.yolo_classes`. The class order in the ONNX file must match that list exactly.

## Results (`results/model_a/`)

| File | Contents |
|---|---|
| `args.yaml` | Training arguments used for the run |
| `results.csv` | Per-epoch losses and validation metrics |
| `results.png` | Plot of the training curves |
| `eval_modelA.csv` | Per-class precision, recall, mAP50 and mAP50-95 on each evaluation set |
| `conf_sweep_val_modelA.csv` | Validation sweep over confidence thresholds, with the best threshold and F1 per class |
| `test_fixed_thresholds_modelA.csv` | Test-set precision and recall at the fixed 0.45 threshold compared with the per-class thresholds |
| `confusion_matrix_normalized.png` | Normalized confusion matrix |
| `BoxPR_curve.png` | Precision-recall curves per class |

## Data and weights

Datasets and model weights are not stored in git. They are kept on Google Drive.
