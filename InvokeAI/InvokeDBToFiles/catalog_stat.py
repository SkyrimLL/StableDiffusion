import json
import os

import pandas as pd


def catalog_stat(target_path):
    catalog_filename = os.path.join(target_path, "images_catalog.json")
    with open(catalog_filename) as catalog_file:
        json_response = json.load(catalog_file)

    catalog_df = pd.json_normalize(json_response["images"])
    models_df = catalog_df["metadata.model.name"].value_counts()
    print("Top 10 models:")
    print(models_df.head(10))


def main():
    with open("invokedb_manifest.json", "r") as config_file:
        manifest = json.load(config_file)

    catalog_stat(manifest["target_path"])


if __name__ == "__main__":
    main()
