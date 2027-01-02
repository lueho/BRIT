# Inventories Module

## Overview
The Inventories module is a core component of the Bioresource Inventory Tool (BRIT) that enables users to create, configure, and run inventory scenarios for bioresources. It provides functionality for calculating the availability and distribution of various bioresource feedstocks across geographic regions using different inventory algorithms.

## Features
- Creation and management of inventory scenarios
- Configurable streams: a base quantity multiplied by named factors
- Reusable stream templates, lookup tables, temporal profiles and composition splits
- Integration with geographic datasets for spatial analysis
- Support for multiple feedstock types
- Calculation of bioresource availability and distribution
- Visualization of inventory results on maps
- Export of scenario summaries and results

## Models

### Scenario
The central model representing an inventory scenario:
- Basic information (name, description)
- Status tracking (configured, running, completed, etc.)
- Methods for managing feedstocks, geodatasets, and inventory algorithms
- Configuration management
- Result tracking and visualization

### InventoryAlgorithm
Represents algorithms used to calculate bioresource inventories:
- Name and description
- Module and function references
- Default parameter values
- Methods for discovering available modules and functions

### InventoryAlgorithmParameter
Represents parameters for inventory algorithms:
- Name and description
- Default value
- Associated algorithm

### InventoryAlgorithmParameterValue
Represents specific values for algorithm parameters:
- Value (string, numeric, boolean)
- Associated parameter and configuration

### ScenarioStatus
Tracks the status of scenarios:
- Status options (configured, running, completed, error)
- Associated scenario

### ScenarioInventoryConfiguration
Represents the configuration of an inventory algorithm for a specific scenario:
- Associated scenario, feedstock, and algorithm
- Parameter values
- Methods for saving and retrieving configurations

### RunningTask
Tracks running inventory calculation tasks:
- Task ID
- Associated scenario

### InventoryStream and StreamTemplate
A stream combines a material with a base quantity (direct amount, feature count,
clipped area or sum of a column) and a chain of factors. A template reuses this
definition in another scenario. The optional mass basis describes the **output**;
choosing fresh or dry matter does not perform a moisture conversion.

### Results
Each evaluation writes a staged `Layer` per stream or algorithm/material pair.
The layer records the scenario, material, source, optional sample series, run ID
and mass basis. Only the current run can publish its staged layers. Publication
replaces the previous results in one transaction; a failed run leaves them intact.

- `ResultFeature` stores geometry, optional production and standard deviation in
  the layer total's unit, and sparse JSON properties. GeoJSON exposes these as
  flat properties. A missing amount is not a measured zero.
- `ResultValue` stores totals, supporting measures, component amounts and
  seasonal amounts. An empty `process_step` denotes the source. Charts and
  summaries add only source totals, never their breakdowns or process outputs.
  Component IDs and names are snapshots: deleting a component clears its live
  reference without removing past amounts or merging same-named chart series.
- Comparable mass flows use `Mg/a`. A mass without a period retains its unit.
  Different units or mass bases are not added together. Timestep exports contain
  the actual reported amounts, not a copy of annual production for each period.

`Layer.table_name` is a compatibility key for map URLs, not a database table.
See the [upgrade procedure](../docs/02_developer_guide/initial_data_management.md#upgrading-inventory-results)
before migrating an existing database.

## Entity Relationship Diagram

```mermaid
erDiagram
    Scenario ||--o{ ScenarioStatus : "has"
    Scenario ||--o{ ScenarioInventoryConfiguration : "configures"
    Scenario ||--o{ RunningTask : "runs"
    Scenario ||--o{ InventoryStream : "defines"
    StreamTemplate |o--o{ InventoryStream : "instantiates"
    Scenario ||--o{ Layer : "publishes"
    InventoryStream |o--o{ Layer : "produces"
    InventoryAlgorithm |o--o{ Layer : "produces"
    Layer ||--o{ ResultFeature : "maps"
    Layer ||--o{ ResultValue : "measures"

    ScenarioInventoryConfiguration ||--o{ InventoryAlgorithmParameterValue : "has"
    ScenarioInventoryConfiguration }o--|| InventoryAlgorithm : "uses"

    InventoryAlgorithm ||--o{ InventoryAlgorithmParameter : "defines"
    InventoryAlgorithmParameter ||--o{ InventoryAlgorithmParameterValue : "has_value"

    Scenario {
        string name
        text description
        boolean is_configured
        boolean is_running
        boolean is_completed
    }

    ScenarioStatus {
        string status
    }

    InventoryAlgorithm {
        string name
        string module
        string function
        text description
    }

    InventoryAlgorithmParameter {
        string name
        string default_value
        text description
    }

    InventoryAlgorithmParameterValue {
        string value
    }

    ScenarioInventoryConfiguration {
        string feedstock
    }

    RunningTask {
        string task_id
    }
```

## Views
The module provides a comprehensive set of views for managing inventory scenarios:
- CRUD operations for scenarios
- Views for adding, updating, and removing inventory algorithms
- Views for downloading scenario summaries and results
- Views for loading options for catchments, geodatasets, algorithms, and parameters
- API views for result maps
- Views for scenario evaluation progress and results

## Integration
The Inventories module integrates with other BRIT modules:
- Maps module for spatial representation and visualization
- Materials module for feedstock information
- Distributions module for temporal profiles and timesteps

## Usage
This module is used to:
- Create inventory scenarios for different bioresources
- Configure and run inventory calculations
- Visualize the spatial distribution of bioresources
- Export inventory results for further analysis
- Support decision-making for bioresource management and utilization
