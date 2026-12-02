provider "aws" {
  region = "eu-west-1"

  default_tags {
    tags = {
      Project     = "internal-api"
      Environment = "staging"
      ManagedBy   = "infrapilot"
    }
  }
}
