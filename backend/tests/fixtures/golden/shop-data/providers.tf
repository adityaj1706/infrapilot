provider "aws" {
  region = "us-west-2"

  default_tags {
    tags = {
      Project     = "shop-data"
      Environment = "staging"
      ManagedBy   = "infrapilot"
    }
  }
}
