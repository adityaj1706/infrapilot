provider "aws" {
  region = "us-east-1"

  default_tags {
    tags = {
      Project     = "site-assets"
      Environment = "dev"
      ManagedBy   = "infrapilot"
    }
  }
}
